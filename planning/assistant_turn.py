"""助手提案的结构化校验与确定性不变量裁决。"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from .assistant_draft import OPTIONAL_CONFIRMATION_FIELDS, normalize_reservation_lines

CHILD_DATE_NOTICE = "这是跨日计划的单日子行程，不能单独改期或切换跨日模式，以免破坏母计划与子行程的日期映射。该天其他条件仍可修改。"


SCALAR_FIELDS = (
    "trip_mode", "trip_date", "departure_date", "return_date", "origin_code", "lodging_code",
    "depart", "deadline", "daily_depart", "daily_deadline", "budget_yuan", "reservation_preference",
    "recommendation_action",
)
LIST_FIELDS = (
    "candidate_codes", "must_visit_codes", "interest_tags", "recommended_codes",
    "reservation_codes", "reservation_lines", "seed_order", "excluded_codes",
)
FIELD_LABELS = {
    "trip_mode": "单日还是跨日", "trip_date": "出游日期", "departure_date": "出发日期",
    "return_date": "返程日期", "origin_code": "出发地点", "lodging_code": "住宿附近的地点",
    "depart": "出发时间", "deadline": "最晚返回", "daily_depart": "每天出发时间",
    "daily_deadline": "每天回住宿时间", "budget_yuan": "单人门票预算",
    "reservation_preference": "预约偏好", "candidate_codes": "想去的景点",
    "must_visit_codes": "必去景点", "interest_tags": "兴趣偏好",
    "recommended_codes": "推荐景点", "reservation_codes": "预约情况",
    "reservation_lines": "预约日期", "seed_order": "景点顺序", "excluded_codes": "排除景点",
}
COLLECTION_COMMANDS = (
    "add_candidates", "remove_candidates", "replace_candidates", "add_must_visit",
    "remove_must_visit", "exclude_places", "restore_places", "confirm_reservations", "cancel_reservations",
)
PLACE_LIST_FIELDS = (
    "add_candidates", "remove_candidates", "replace_candidates", "add_must_visit",
    "remove_must_visit", "exclude_places", "restore_places", "candidate_codes",
    "must_visit_codes", "excluded_codes", "recommended_codes", "seed_order",
)
PLANNING_TOOLS = ("chat", "update_plan")
CHILD_DATE_LOCKED = ("departure_date", "return_date", "trip_mode", "lodging_code", "daily_depart", "daily_deadline")
VALID_ENUMS = {
    "trip_mode": {"", "single", "multiday"},
    "reservation_preference": {"", "not_required", "any"},
    "recommendation_action": {"", "recommend", "replace", "relax"},
}
CLOCK_TEXT = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$")
DATE_TEXT = re.compile(r"(?:\d{4}-\d{1,2}-\d{1,2}|(?:(?:\d{4})年)?(?:(?:\d{1,2})月)?\d{1,2}[日号])")


def uncertain_fields(raw):
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(key for key in raw if isinstance(key, str) and key in FIELD_LABELS))


def saved_places_denied(message):
    return bool(re.search(r"(?:不要|别|不必|不用|无需|不需要|不按)\s*(?:再|继续)?\s*"
                          r"(?:按照|按|用|根据|从|导入|读取)?\s*(?:我的|我)?\s*(?:收藏|心愿)", message))


def _slot(field):
    return {
        "trip_date": "departure_date", "reservation_codes": "reservations",
        "reservation_lines": "reservations", "confirm_reservations": "reservations",
        "cancel_reservations": "reservations", "add_candidates": "candidate_codes",
        "remove_candidates": "candidate_codes", "replace_candidates": "candidate_codes",
        "restore_places": "candidate_codes", "add_must_visit": "must_visit_codes",
        "remove_must_visit": "must_visit_codes", "exclude_places": "excluded_codes",
    }.get(field, field)


def _valid_iso_date(value):
    if value == "":
        return True
    try:
        date.fromisoformat(value)
    except (ValueError, TypeError):
        return False
    return True


def _valid_budget(value):
    if value == "":
        return True
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return False
    return amount.is_finite() and 0 <= amount < 100_000_000 and amount == amount.quantize(Decimal("0.01"))


def _valid_clock(value):
    return value == "" or bool(CLOCK_TEXT.fullmatch(value))


def guard_child_dates(patch, uncertain, current_date):
    """原地剔除跨日子行程上的日期/模式变更提案并返回锁定提示。"""
    conflict = (any(key in patch for key in CHILD_DATE_LOCKED)
                or (current_date and patch.get("trip_date", current_date) != current_date)
                or any(key in uncertain for key in (*CHILD_DATE_LOCKED, "trip_date")))
    for key in CHILD_DATE_LOCKED:
        patch.pop(key, None)
    if current_date and patch.get("trip_date", current_date) != current_date:
        patch.pop("trip_date", None)
    uncertain[:] = [key for key in uncertain if key not in (*CHILD_DATE_LOCKED, "trip_date")]
    return [CHILD_DATE_NOTICE] if conflict else []


def _guard_proposal(patch, uncertain, *, message, context):
    notices = []
    question = context.get("pending_question") or {}
    slot = question.get("slot")

    def hold(*fields, notice=None):
        for field in fields:
            if field in patch:
                patch.pop(field)
                key = field if field in FIELD_LABELS else _slot(field)
                if key in FIELD_LABELS and key not in uncertain:
                    uncertain.append(key)
        if notice and notice not in notices:
            notices.append(notice)

    # 1. 跨日子行程的日期与模式锁定校验。
    if context.get("multiday_child"):
        notices.extend(guard_child_dates(patch, uncertain, context.get("conditions", {}).get("trip_date")))

    # 2. 协议字段类型、枚举、日期、时刻与数值格式校验。
    for field in list(patch):
        value = patch[field]
        if field in SCALAR_FIELDS:
            if not isinstance(value, str):
                hold(field)
            elif field in VALID_ENUMS and value not in VALID_ENUMS[field]:
                hold(field)
        elif field in LIST_FIELDS or field in COLLECTION_COMMANDS:
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                hold(field)

    if "budget_yuan" in patch and not _valid_budget(patch["budget_yuan"]):
        hold("budget_yuan")
    for field in ("depart", "deadline", "daily_depart", "daily_deadline"):
        if field in patch and not _valid_clock(patch[field]):
            hold(field)
    for field in ("trip_date", "departure_date", "return_date"):
        if field in patch and not _valid_iso_date(patch[field]):
            hold(field)

    # 3. 目录景点编码存在性校验。
    origins = {item["code"] for item in context.get("origins", []) if isinstance(item, dict) and item.get("code")}
    places = {item["code"] for item in context.get("places", []) if isinstance(item, dict) and item.get("code")}
    origin = patch.get("origin_code")
    if origin and origins and origin not in origins:
        hold("origin_code")
    lodging = patch.get("lodging_code")
    if lodging and (origins or places) and lodging not in (origins | places):
        hold("lodging_code")
    if places:
        for field in PLACE_LIST_FIELDS:
            if field in patch and any(code not in places for code in patch[field]):
                hold(field, notice="部分提到的景点暂未收录，未能应用到当前行程；请从已收录景点中选择。")
    allowed_tags = set(context.get("interest_tags", ()))
    if "interest_tags" in patch and allowed_tags and any(tag not in allowed_tags for tag in patch["interest_tags"]):
        hold("interest_tags")

    # 4. 依据持久化的 pending_question 状态限定短答作用域，不从回复文本反推。
    answer = message.strip(" 。！？?!")
    aliases = [alias for place in (*context.get("origins", []), *context.get("places", []))
               for alias in (place.get("name"), place.get("code"), *place.get("aliases", [])) if alias]
    location_answer = any(answer in (prefix + alias + suffix for prefix in ("", "在", "住", "住在")
                                     for suffix in ("", "附近")) for alias in aliases)
    short = ((slot in ("origin_code", "lodging_code") and location_answer)
             or slot == "reservations" and DATE_TEXT.fullmatch(answer)
             or slot == "budget_yuan" and re.fullmatch(r"(?:[\d,]+(?:\.\d+)?\s*[wW万千]?\s*(?:元|块)?|免费)", answer))
    if short:
        for field in list(patch):
            if field in (*SCALAR_FIELDS, *LIST_FIELDS, *COLLECTION_COMMANDS) and _slot(field) != slot:
                patch.pop(field)
    if slot in ("origin_code", "lodging_code") and not re.search(r"\d\s*[:：点时]|[一二三四五六七八九十]\s*点", message):
        for field in ("depart", "deadline", "daily_depart", "daily_deadline"):
            patch.pop(field, None)

    # 5. 预约场馆编码存在性与日期范围校验。
    if "reservation_codes" in patch and places and any(code not in places for code in patch["reservation_codes"]):
        hold("reservation_codes", notice="请核对预约景点。")
    if "reservation_lines" in patch:
        lines = normalize_reservation_lines(patch["reservation_lines"])
        if len(lines) != len(patch["reservation_lines"]) or (
            places and any(line.split()[1] not in places for line in lines)
        ):
            hold("reservation_lines", notice="请核对预约景点与日期。")
        else:
            dates = context.get("multiday") or {}
            start = patch.get("trip_date") or dates.get("departure_date")
            end = patch.get("return_date") or dates.get("return_date")
            in_range = [line for line in lines
                        if not (start and line.split()[0] < start or end and line.split()[0] > end)]
            if len(in_range) < len(lines):
                notice = "请核对预约日期，填写行程日期范围内的具体日期。"
                if in_range:
                    patch["reservation_lines"] = in_range
                    if notice not in notices:
                        notices.append(notice)
                else:
                    hold("reservation_lines", notice=notice)
    if "cancel_reservations" in patch and places:
        valid_cancel = True
        for item in patch["cancel_reservations"]:
            if item in places:
                continue
            normalized = normalize_reservation_lines([item])
            if len(normalized) != 1 or normalized[0].split()[1] not in places:
                valid_cancel = False
                break
        if not valid_cancel:
            hold("cancel_reservations", notice="请核对要取消预约的景点与日期。")

    for field in uncertain:
        patch.pop(field, None)
    return notices


def saved_required_all(message):
    for clause in reversed(re.split(r"[，,。；;\n]", message)):
        if re.search(r"(?:收藏|心愿).*(?:全部|全都|都|每个|每处).*(?:必去|必须|一定要去)|(?:全部|所有).*(?:收藏|心愿).*(?:必去|必须|一定要去)", clause):
            return not re.search(r"不必|不用|无需|不需要|不是|不一定|不要|别|取消", clause)
    return False


def read_only_draft_explanation(message):
    """识别纯只读说明类提问，排除夹带修改或查询的复合请求。"""
    text = re.sub(r"[\s，,。！？?!]", "", message)
    prefix = r"(?:你|请|先|再|能不能|可以|能|帮我|给我|说说|解释|一下)*"
    question = r"为什么(?:要)?(?:这么|这样)(?:安排|规划)(?:吗|呢|呀|吧)?"
    explanation = r"(?:解释|说说)(?:一下)?(?:当前|现在)?的?(?:安排|规划)(?:思路|原因)?(?:吗|呢|呀|吧)?"
    return bool(re.fullmatch(prefix + "(?:" + question + "|" + explanation + ")", text))


def normalize_decision(decision, *, message, context):
    """校验结构不变量并限定短答作用域，不重复解析自然语言正文。"""
    if decision.get("error") or context.get("trip_status") == "in_progress":
        return decision
    calls = decision["arguments"]["calls"] if decision["tool"] == "batch" else [decision]
    if saved_places_denied(message):
        calls = [call for call in calls if call["tool"] != "use_saved_places"]
        if not calls:
            return {"tool": "chat", "arguments": {"reply": "保留当前安排，不导入收藏。"}}
    planning, others = [], []
    for call in calls:
        (planning if call["tool"] in PLANNING_TOOLS and (call["tool"] != "chat" or any(
            field in call["arguments"] for field in (*SCALAR_FIELDS, *LIST_FIELDS, *COLLECTION_COMMANDS, "uncertain_fields")
        )) else others).append(call)
    if not planning:
        return calls[0] if len(calls) == 1 else {"tool": "batch", "arguments": {"calls": calls}}
    patch, uncertain, conflicts, reply = {}, [], set(), ""
    for call in planning:
        args = call["arguments"]
        reply = args.get("reply", reply)
        uncertain.extend(uncertain_fields(args.get("uncertain_fields")))
        for field, value in args.items():
            if field not in (*SCALAR_FIELDS, *LIST_FIELDS, *COLLECTION_COMMANDS):
                continue
            field = "trip_date" if field == "departure_date" else field
            if field in COLLECTION_COMMANDS and field != "replace_candidates" and field in patch:
                if isinstance(patch[field], list) and isinstance(value, list):
                    value = list(dict.fromkeys([*patch[field], *value]))
                else:
                    conflicts.add(field)
            elif field in patch and patch[field] != value:
                conflicts.add(field)
            patch[field] = value
    uncertain = list(dict.fromkeys([*uncertain, *sorted(conflicts)]))
    if "departure_date" in uncertain and "trip_date" not in uncertain:
        uncertain.append("trip_date")
    proposed = dict(patch)
    confirmations = patch.pop("confirm_reservations", None)
    if confirmations is not None:
        if not isinstance(confirmations, list) or any(not isinstance(item, str) for item in confirmations):
            if "reservation_codes" not in uncertain:
                uncertain.append("reservation_codes")
            confirmations = None
        else:
            dated, undated, invalid = [], [], False
            for item in confirmations:
                normalized = normalize_reservation_lines([item])
                if len(normalized) == 1:
                    dated.append(normalized[0])
                elif any(sep in item.strip() for sep in (" ", "|")):
                    invalid = True
                else:
                    undated.append(item)
            if invalid:
                if "reservation_lines" not in uncertain:
                    uncertain.append("reservation_lines")
            elif dated:
                patch["reservation_lines"] = dated
            if undated:
                patch["reservation_codes"] = undated
    notices = _guard_proposal(patch, uncertain, message=message, context=context)
    if confirmations is not None:
        accepted_codes = set(patch.pop("reservation_codes", []))
        accepted_lines = set(patch.pop("reservation_lines", []))
        accepted = []
        for item in confirmations:
            normalized = normalize_reservation_lines([item])
            if len(normalized) == 1:
                if normalized[0] in accepted_lines:
                    accepted.append(normalized[0])
            elif item in accepted_codes:
                accepted.append(item)
        if accepted or not confirmations:
            patch["confirm_reservations"] = accepted
    # 先将预约陈述归一化后再检测是否存在待确认拦截。
    if isinstance(proposed.get("confirm_reservations"), list):
        proposed["confirm_reservations"] = [
            (normalize_reservation_lines([item]) or [item])[0]
            for item in proposed["confirm_reservations"] if isinstance(item, str)
        ]
    held = any(key not in OPTIONAL_CONFIRMATION_FIELDS and patch.get(key) != value
               for key, value in proposed.items())
    retain_reply = not (notices or held or any(key not in OPTIONAL_CONFIRMATION_FIELDS for key in uncertain))
    if any("departure_date" in call["arguments"] for call in planning) and "trip_date" in patch:
        patch["departure_date"] = patch.pop("trip_date")
    patch["uncertain_fields"] = list(dict.fromkeys(uncertain))
    if reply and retain_reply:
        patch["reply"] = reply
    if notices:
        patch["_notices"] = notices
    normalized = {"tool": "update_plan", "arguments": patch}
    return normalized if not others else {"tool": "batch", "arguments": {"calls": [normalized, *others]}}
