"""行程助手的 DeepSeek 工具调用适配，复用共享 AI 预算。"""

import json
from time import perf_counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from aiadapter.client import parse_chat_body
from aiadapter.redact import redact_mapping
from aiadapter.errors import AiInFlight, AiInputTooLarge, BudgetExhausted, LiveDisabledError

from . import ai_budget, ai_services, management_metrics
from .errors import IdempotencyConflict, InvalidInput
from .idempotency import payload_hash
from .models import AiLedger, IdempotencyRecord
from .assistant_turn import read_only_draft_explanation
from .assistant_request import build_request, RequestCapacityError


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
                    "reply": _text("回复；条件另填"),
                    **properties,
                },
                "required": list(required), "additionalProperties": False,
            },
        },
    }


PLAN_PROPERTIES = {
    "trip_mode": {"type": "string", "enum": ["", "single", "multiday"],
                  "description": "single单日；multiday跨日"},
    "trip_date": _text("单日日期YYYY-MM-DD"),
    "origin_code": _text("用户指定的origins编号"),
    "depart": _text("出发HH:MM"),
    "deadline": _text("最后一天回原起点截止HH:MM"),
    "budget_yuan": _text("单人门票元数数字字符串，免费0"),
    **{name: _list(description) for name, description in (
        ("add_candidates", "新增候选编号"), ("remove_candidates", "移除候选编号及其必去预约"),
        ("replace_candidates", "仅显式只去这些时全量重设候选；空数组清空"),
        ("add_must_visit", "新增必去编号并加入候选"), ("remove_must_visit", "取消必去，保留候选"),
        ("exclude_places", "新增本次排除编号"), ("restore_places", "明确恢复排除编号并加入候选"),
        ("confirm_reservations", "新增预约：单日编号；跨日YYYY-MM-DD 编号；日期未定仅编号"),
        ("cancel_reservations", "取消预约：编号取消该景点全部；YYYY-MM-DD 编号取消该日"),
    )},
    "interest_tags": _list("interest_tags中的名称"),
    "reservation_preference": {"type": "string", "enum": ["", "not_required", "any"],
                               "description": "not_required只选免预约；any取消偏好"},
    "seed_order": _list("候选或推荐编号的建议顺序"),
    "recommendation_action": {"type": "string", "enum": ["", "recommend", "replace", "relax"],
        "description": "推荐recommend；替换replace；减少景点relax"},
    "uncertain_fields": _list("本轮待澄清字段名；保留旧值"),
}
TRIP_PROPERTIES = {
    **PLAN_PROPERTIES,
    "departure_date": _text("跨日出发YYYY-MM-DD"),
    "return_date": _text("跨日返程YYYY-MM-DD，晚于出发"),
    "lodging_code": _text("住宿origins或places编号，可同起点"),
    "daily_depart": _text("用户指定的每天离开住宿HH:MM"),
    "daily_deadline": _text("用户指定的每天回住宿HH:MM，非最后返程"),
}
TOOLS = [
    _tool("chat", "普通交流、回答使用问题或提出需要澄清的问题", {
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
    _tool("update_plan", "新建或修改未开始行程的单日/跨日草稿", TRIP_PROPERTIES),
    _tool("adjust_remaining", "根据执行中的当前位置、时间或跳过要求调整剩余路线", {
        "location_code": _text("用户明确说的当前位置编号，必须来自目录"),
        "adjust_time": _text("用户报告的当前时刻，24 小时制 HH:MM"),
        "adjust_leave": _text("用户给出的预计离开时刻，24 小时制 HH:MM"),
        "skip_codes": _list("用户明确想跳过的景点编号"),
    }),
    _tool("open_publish_preview", "打开当前行程的分享或发布预览", {}),
]
ALLOWED_TOOLS = {item["function"]["name"]: item["function"]["parameters"]["properties"] for item in TOOLS}
REQUIRED_ARGUMENTS = {item["function"]["name"]: item["function"]["parameters"]["required"] for item in TOOLS}
INSTRUCTIONS = (
    "长沙自驾助手。conditions是已存事实，today是今天；短答仅回答pending_question槽位。"
    "规划只用update_plan；trip_mode显式优先，否则由跨日字段与当前草稿判定；单日trip_date，跨日departure_date/return_date。"
    "标量仅传变化项，省略保留，空串清空。集合只传本轮增量，绝不重抄旧清单："
    "add_candidates/remove_candidates增删候选；add_must_visit/remove_must_visit增删必去；"
    "exclude_places排除并清理候选必去预约；restore_places仅用户明确重新选入时恢复；本轮排除优先。"
    "replace_candidates仅承接只去这些、其他不要的显式全量重设，[]清空；普通增删不得使用。"
    "confirm_reservations新增明确已预约事实：单日编号，跨日YYYY-MM-DD 编号，日期未定仅编号；"
    "跨日用户说已预约某景点但未说明日期时，必须将该景点编号写入confirm_reservations（仅编号），"
    "不要只放入uncertain_fields，以便卡片标明‘已预约 · 日期待确认’。"
    "cancel_reservations编号取消该景点全部预约，YYYY-MM-DD 编号仅取消该日。省略或[]不取消旧预约。"
    "否定、不确定或冲突字段省略，uncertain_fields填对应条件字段并追问，旧值保留。地点取origins/places编号，不代选起点；兴趣取interest_tags。"
    "用户提到的景点不在places目录时严禁替换，告知暂未收录/不可规划；reply严禁声称已加入或设为必去。"
    "日期YYYY-MM-DD，时间24小时HH:MM；查询日、预约日不得改出游日。明天/后天/大后天按today加1/2/3天，"
    "次日/隔天相对明确出发日加1天，第N天加N-1天；明天出发后天回来分别按today换算，勿再对出发日加2。"
    "depart首日出发，deadline末日回原起点，daily_depart/daily_deadline每天离开/回住宿。"
    "跨日第一天X点出发/最后一天Y点返回必须填depart与deadline，不可仅填daily_depart/daily_deadline。"
    "lodging_code仅用户明确说明住宿地时填写，可同起点；未说明必须省略并追问，严禁默认代填起点。"
    "budget_yuan是一位普通成人全程标准门票上限元数字串，免费0，1w=10000；单笔明确预算照记。"
    "不支持预算不限；用户说不限/清空预算时说明需提供具体单人门票上限数字，不要清空预算。"
    "住宿油费餐饮或多人合计口径不明先追问，不擅自当单人门票；明确两人门票共300可换算150；单人每天X元且已知天数按全程换算，天数未明先追问。"
    "recommendation_action推荐recommend、换批replace、减少relax由后台补候选；免预约偏好not_required，取消any。"
    "relax仅已有较多候选且需缩减时使用；仅1个景点想轻松一点不传relax。"
    "收藏用use_saved_places，mode=append加入/replace只按收藏；仅明确收藏全部必去填require_all=yes，否定不调用。"
    "查询用find_places(query非空)/find_trips，查询可与规划同轮；只读交流用chat且reply非空。"
    "用户同一句话既问景点门票/开放时间等资料，又提出出游规划条件时，必须在同一轮同时调用find_places和update_plan。"
    "所有reply仅作问答与追问，不声称已保存、已修改或已预约成功，实际变更由后端回执说明。"
    "调用update_plan时，不要在reply中复述日期、起点、预算、景点清单等已由后端回执和卡片展示的条件；"
    "无额外问答或追问时reply留空串，只作简短问答或追问；但提到的景点未收录时必须在reply明确告知暂未收录。"
    "助手不能直接生成路线；用户要求生成时引导点击页面「确认并生成路线」按钮，严禁回复正在生成。"
    "执行调整用adjust_remaining，按execution完成/剩余站点及位置，仅跳过skippable_codes；这里不明先问。"
    "reported_time上次报告，server_time当前，返程截止不是当前时间；预览需用户确认应用。"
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


def _decision(result):
    if not result.ok:
        if result.error_code == AiInputTooLarge.code:
            return {"error": "input_too_large"}
        if result.raw and result.raw.status_code == 200:
            # 共享适配器会为不完整输出保留原始响应与用量。
            # 此类情况按协议失败处理，不尝试执行残缺参数。
            parsed, parse_error = parse_chat_body(result.raw.body_text, allow_tools=True)
            finish_reason = parsed.get("finish_reason", result.detail.get("finish_reason", ""))
            reason = ("上游长度截断，工具参数不可执行" if finish_reason == "length" else
                      "上游响应 JSON 残缺或无效" if parse_error else "上游响应未完整结束")
            return {"error": "invalid_tool", "code": result.error_code, "diagnostic": {
                "reason": reason, "finish_reason": finish_reason,
                "tool_calls": redact_mapping(list(parsed.get("tool_calls", ())), limit=3000),
                "detail": redact_mapping(result.detail, limit=3000),
            }}
        return {"error": "unavailable", "code": result.error_code}
    calls = result.chat.tool_calls
    if not calls and result.chat.content.strip():
        return {"tool": "chat", "arguments": {"reply": result.chat.content.strip()}}
    decisions = []
    reason = "响应缺少工具调用"
    for call in calls:
        if not isinstance(call, dict) or call.get("type") != "function":
            reason = "工具调用不是 function 对象"
            break
        function = call.get("function")
        if not isinstance(function, dict):
            reason = "工具调用缺少 function 对象"
            break
        name = function.get("name")
        if not isinstance(name, str) or name not in ALLOWED_TOOLS:
            reason = "工具名不符合协议"
            break
        raw_arguments = function.get("arguments")
        if not isinstance(raw_arguments, str):
            reason = f"{name}: arguments 必须是 JSON 字符串"
            break
        try:
            arguments = json.loads(raw_arguments)
        except (ValueError, RecursionError):
            reason = f"{name}: 参数 JSON 残缺或无效"
            break
        reason = _argument_error(arguments, ALLOWED_TOOLS[name], REQUIRED_ARGUMENTS[name])
        if reason:
            reason = f"{name}: {reason}"
            break
        decisions.append({"tool": name, "arguments": arguments})
    if decisions and len(decisions) == len(calls):
        if len(decisions) == 1:
            return decisions[0]
        return {"tool": "batch", "arguments": {"calls": decisions}}
    diagnostic = redact_mapping({"reason": reason, "finish_reason": result.chat.finish_reason,
                                 "tool_calls": list(calls)}, limit=3000)
    return {"error": "invalid_tool", "diagnostic": diagnostic}


def _argument_error(arguments, properties, required=()):
    if not isinstance(arguments, dict):
        return "参数必须是对象"
    for key in required:
        if key not in arguments:
            return f"缺少必填字段 {key}"
        if isinstance(arguments[key], str) and not arguments[key].strip():
            return f"必填字段 {key} 不能为空或纯空白"
    unknown = set(arguments) - properties.keys()
    if unknown:
        return "非法字段: " + ", ".join(sorted(unknown))
    for key, value in arguments.items():
        if properties[key]["type"] == "string" and isinstance(value, str):
            if "enum" in properties[key] and value not in properties[key]["enum"]:
                return f"字段 {key} 枚举值不符合协议"
            continue
        if properties[key]["type"] == "array" and isinstance(value, list) and all(
            isinstance(item, str) for item in value
        ):
            continue
        return f"字段 {key} 类型不符合协议"
    return ""


def _checked(response):
    error = response.get("error")
    if error == "input_too_large":
        raise InvalidInput("当前请求超出助手单次处理容量，出游条件已保留。请简化输入，或改用引导规划、跨日规划继续安排。")
    if error == "invalid_tool":
        raise InvalidInput("这次回复没能处理好，已有安排已保留，请再发一次。")
    if error == "budget":
        raise BudgetExhausted("系统 AI 预算不足。")
    if error:
        raise LiveDisabledError("暂时无法连接 DeepSeek。")
    lifecycle_fields = {"phase", "call_uid", "reserved_at", "dispatched_at", "settled_at"}
    return {key: value for key, value in response.items() if key not in lifecycle_fields}


def _phase(record, phase, **detail):
    if record is None:
        return
    before = record.response_json
    data = {**before, **detail, "phase": phase, f"{phase}_at": timezone.now().isoformat()}
    if not IdempotencyRecord.objects.filter(pk=record.pk, response_json=before).update(response_json=data):
        raise AiInFlight("这次请求已收口，请刷新后查看结果。")
    record.response_json = data


def _recover_stale(record):
    data = record.response_json
    phase = data.get("phase")
    if data and phase not in ("reserved", "dispatched"):
        return
    when = parse_datetime(data.get(f"{phase}_at", "")) or record.created_at
    if timezone.now() - when < timedelta(seconds=getattr(settings, "ASSISTANT_INFLIGHT_TIMEOUT_SECONDS", 300)):
        raise AiInFlight("助手正在处理这次请求。")
    with transaction.atomic():
        _phase(record, "settled", error="interrupted", diagnostic="请求陈旧且未取得终态", interrupted_phase=phase)
        ledger = AiLedger.objects.filter(call_uid=data.get("call_uid", "")).first()
        if ledger:
            reservation = ai_budget.Reservation(micros=ledger.reserved_micros, input_tokens=0,
                output_tokens=0, call_uid=ledger.call_uid, reserved=True)
            if phase == "dispatched":
                ai_budget.settle(reservation=reservation, actual_micros=None, note="已发送请求中断，按预留保守结算")
            else:
                ai_budget.release(reservation=reservation, note="未发送请求陈旧，释放预留")


def interpret(*, message, context, user, trip_id, request_key):
    """在预留预算或发起单次网络调用前先登记请求。"""
    # 服务端当前时间仅提供给模型参考，不属于用户输入或执行事实。
    identity_context = dict(context)
    if isinstance(context.get("execution"), dict):
        identity_context["execution"] = {key: value for key, value in context["execution"].items()
                                         if key != "server_time"}
    digest = payload_hash({"trip": trip_id, "message": message, "context": identity_context})
    record, created = IdempotencyRecord.objects.get_or_create(
        owner=user, scope="assistant-deepseek", key=request_key, defaults={"payload_hash": digest},
    )
    if record.payload_hash != digest:
        raise IdempotencyConflict("这次提交已经更新，请刷新后重试。")
    if not created:
        _recover_stale(record)
        return _checked(record.response_json)

    started, observation = perf_counter(), {}
    try:
        try:
            client = ai_services.build_client()
        except (OSError, ValueError):
            response = {"error": "unavailable"}
        else:
            response = _call(client, message=message, context=context, observation=observation, record=record)
        _phase(record, "settled", **response)
    except Exception as exc:
        if not isinstance(exc, AiInFlight) and record.response_json.get("phase") != "settled":
            try:
                _phase(record, "settled", error="system_error", diagnostic=type(exc).__name__)
            except AiInFlight:
                pass  # 并发请求已完成终态结算。
        management_metrics.record_assistant(record, {"error": "system_error"},
            duration_ms=round((perf_counter() - started) * 1000), observation=observation)
        raise
    management_metrics.record_assistant(record, response,
        duration_ms=round((perf_counter() - started) * 1000), observation=observation)
    return _checked(response)


def _call(client, *, message, context, observation=None, record=None):
    if not client.config.live_available:
        return {"error": "unavailable"}
    with transaction.atomic():
        reservation, blockers = ai_services._reserve_for_call(config=client.config, is_mock=False, stage=STAGE)
        if not blockers:
            _phase(record, "reserved", call_uid=reservation.call_uid)
    if blockers:
        return {"error": "budget"}
    if observation is not None:
        observation.update(call_uid=reservation.call_uid, model=client.config.model_id)
    dispatched = False
    try:
        packet = build_request(instructions=INSTRUCTIONS, context=context, message=message,
                               config=client.config, tools=TOOLS)
        if observation is not None:
            observation.update(input_bytes=packet.input_bytes, history_messages_removed=packet.history_messages_removed)
        _phase(record, "dispatched")
        dispatched = True
        result = client.chat_messages(messages=packet.messages, tools=packet.tools, tool_choice="required")
    except RequestCapacityError:
        ai_budget.release(reservation=reservation, note="请求内容超出处理容量，未发送请求")
        return {"error": "input_too_large"}
    except Exception:
        if dispatched:
            ai_budget.settle(reservation=reservation, actual_micros=None, note="已发送请求异常，按预留保守结算")
        else:
            ai_budget.release(reservation=reservation, note="发送前异常，释放预留")
        raise
    _settle(reservation, result)
    decision = _decision(result)
    if (decision.get("error") == "invalid_tool" and not context.get("trip_status")
            and context.get("conditions") and read_only_draft_explanation(message)):
        # 视图层仅依据已保存草稿作只读说明，不执行或修补残缺 JSON。
        decision = {"tool": "chat", "arguments": {"reply": "我按已经记录的出游条件说明安排。"},
                    "recovered_from": decision}
    return decision
