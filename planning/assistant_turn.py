"""Normalize one conversational turn into a sparse patch and independent queries."""

import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
from .errors import InvalidInput


SCALAR_FIELDS = (
    "trip_mode", "trip_date", "departure_date", "return_date", "origin_code", "lodging_code",
    "depart", "deadline", "daily_depart", "daily_deadline", "budget_yuan", "reservation_preference",
    "recommendation_action",
)
LIST_FIELDS = (
    "candidate_codes", "must_visit_codes", "interest_tags", "recommended_codes",
    "reservation_codes", "reservation_lines", "seed_order",
    "excluded_codes",
)
FIELD_LABELS = {
    "trip_mode": "单日还是跨日", "trip_date": "出游日期", "departure_date": "出发日期",
    "return_date": "返程日期", "origin_code": "出发地点", "lodging_code": "住宿附近的地点",
    "depart": "出发时间", "deadline": "最晚返回", "daily_depart": "每天出发时间",
    "daily_deadline": "每天回住宿时间", "budget_yuan": "单人门票预算",
    "reservation_preference": "预约偏好", "candidate_codes": "想去的景点",
    "must_visit_codes": "必去景点", "interest_tags": "兴趣偏好",
    "recommended_codes": "推荐景点", "reservation_codes": "预约情况",
    "reservation_lines": "预约日期", "seed_order": "景点顺序",
}
PLANNING_TOOLS = ("chat", "plan_trip", "revise_trip", "explain_multiday_request")
NUMBER = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+)"
CLOCK = re.compile(
    r"(?P<period>凌晨|清晨|早上|上午|中午|下午|晚上|傍晚|晚间)?\s*"
    r"(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]+)"
    r"(?:(?:[:：])(?P<minute>\d{2})(?::(?P<second>\d{2}))?|[点时](?P<half>半)?(?P<minutes>\d{1,2})?分?)"
)
DATE_TEXT = re.compile(r"(?:\d{4}-\d{1,2}-\d{1,2}|(?:(?:\d{4})年)?(?:(?:\d{1,2})月)?\d{1,2}[日号])")
DATE_RANGE = re.compile(
    r"(?:(?P<year>\d{4})年)?(?P<month>\d{1,2})月(?P<start>\d{1,2})[日号]?"
    r"\s*(?:到|至|[—–~～])\s*(?:(?P<end_month>\d{1,2})月)?(?P<end>\d{1,2})[日号]"
)
CHANGE = re.compile(r"改|调整|换|设为|变成")


def _booking_date_only(text):
    if not re.search(r"预约|约好|订票|入馆日期|参观日期", text):
        return False
    if re.search(r"出发|出门|启程|返程|返回|回来|回去", text):
        return False
    return not (DATE_RANGE.search(text) and re.search(r"出游|自驾|行程|旅游|游玩|在.+玩", text))


def uncertain_fields(raw):
    """Unrecognized model annotations do not invalidate validated business values."""
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(key for key in raw if isinstance(key, str) and key in FIELD_LABELS))


def _number(text):
    if text.replace(".", "", 1).isdigit():
        return Decimal(text)
    digits = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    total, section, current = 0, 0, 0
    for character in text:
        if character in digits:
            current = digits[character]
        elif character == "万":
            total += (section + current) * 10000
            section, current = 0, 0
        else:
            section += (current or 1) * {"十": 10, "百": 100, "千": 1000}[character]
            current = 0
    return Decimal(total + section + current)


def _clock(match):
    hour = int(_number(match["hour"]))
    minute = int(match["minute"] or match["minutes"] or (30 if match["half"] else 0))
    second = int(match["second"] or 0)
    if match["period"] in ("下午", "晚上", "傍晚", "晚间") and hour < 12:
        hour += 12
    if match["period"] == "凌晨" and hour == 12:
        hour = 0
    if hour < 24 and minute < 60 and second < 60:
        return f"{hour:02d}:{minute:02d}:{second:02d}"
    return None


def _question(context):
    conversation = context.get("conversation", [])
    last = next((item["content"] for item in reversed(conversation) if item["role"] == "assistant"), "")
    if "还需要" in last:
        return last.rsplit("还需要", 1)[1]
    return last.splitlines()[-1] if last.endswith(("？", "?")) else ""


def _field_cue(field, message):
    clock = bool(CLOCK.search(message))
    day = bool(DATE_TEXT.search(message) or re.search(r"今天|明天|后天|[周星期礼拜][一二三四五六日天]|日期|原来", message))
    daily = bool(re.search(r"每天|每日|每晚", message))
    returning = bool(re.search(r"回来|回去|返回|返程|回到|回住宿|截止|最晚", message))
    departing = bool(re.search(r"出发|出门|启程|走", message))
    if field in ("depart", "daily_depart"):
        return clock and departing and (daily == (field == "daily_depart"))
    if field in ("deadline", "daily_deadline"):
        return clock and returning and (daily == (field == "daily_deadline"))
    if field in ("trip_date", "departure_date"):
        return any(
            not _booking_date_only(clause) and
            (DATE_TEXT.search(clause) or re.search(r"今天|明天|后天|(?:周|星期|礼拜)[一二三四五六日天]|日期|原来", clause))
            and (not re.search(r"回来|回去|返回|返程", clause) or re.search(r"出发|出门", clause))
            for clause in re.split(r"[，,。；;\n]", message)
        )
    if field == "return_date":
        return bool(DATE_RANGE.search(message)) or any(
            (DATE_TEXT.search(clause) or re.search(r"(?:下周|本周|这周|周|星期|礼拜)[一二三四五六日天]|今天|明天|后天", clause))
            and re.search(r"回来|回去|返回|返程", clause)
            for clause in re.split(r"[，,。；;\n]", message)
        )
    patterns = {
        "trip_mode": r"一天|一日|单日|当天|跨日|多天|几天",
        "origin_code": r"出发|起点|出发地|从.+(?:走|出门|启程)",
        "lodging_code": r"住|酒店|落脚",
        "budget_yuan": r"预算|门票.*(?:元|块)|(?:元|块).*预算",
        "reservation_preference": r"预约|免约",
        "candidate_codes": r"想去|要去|不去|加入|添加|加一个|换.*景点|去掉|取消",
        "must_visit_codes": r"必去|一定|必须|去掉|取消|换|不去|没约上|未约上",
        "recommended_codes": r"推荐|安排|帮.*选|免预约|不用预约|不需要预约",
        "seed_order": r"顺序|排序|先去|推荐|安排",
        "reservation_codes": r"预约|约好|没约上|未约上|取消",
        "reservation_lines": r"预约|约好|没约上|未约上|取消",
        "interest_tags": r"喜欢|偏好|亲子|带孩子|带小孩|历史|自然|博物馆|艺术|古镇|科普|红色",
        "recommendation_action": r"推荐|安排|挑|选|随便|都行|轻松|太赶|换",
    }
    return bool(re.search(patterns.get(field, r"(?!)"), message))


def _context_clock(match, field, old):
    value = _clock(match)
    previous = old.get(field, "")
    if value and not match["period"] and previous and int(value[:2]) < 12 and int(previous[:2]) >= 12:
        value = f"{int(value[:2]) + 12:02d}" + value[2:]
    return value


def _cancelled_venue_updates(message, context):
    if not re.search(r"没约上|未约上|取消.*预约|预约.*取消", message):
        return {}
    old = context.get("conditions", {})
    selected = set(old.get("candidate_codes", []) + old.get("recommended_codes", []) + old.get("must_visit_codes", []))
    places = [p for p in context.get("places", []) if p["code"] in selected]
    matches = [p for p in places if p["name"] in message] or [p for p in places if any(
        word in p["name"] and word in message for word in ("美术馆", "博物馆", "动物园", "书院", "公园", "古镇"))]
    if len(matches) != 1:
        raise InvalidInput("请告诉我要取消哪处景点的预约，其他预约先保留。")
    code = matches[0]["code"]
    updates = {"reservation_codes": [c for c in old.get("reservation_codes", []) if c != code],
               "reservation_lines": [line for line in context.get("multiday", {}).get("reservation_lines", [])
                                     if line.split()[-1:] != [code]],
               "_notices": [f"已移除{matches[0]['name']}的预约确认。"]}
    if re.search(r"换|不去|去掉|移除", message):
        for field in ("candidate_codes", "recommended_codes", "must_visit_codes", "seed_order"):
            updates[field] = [c for c in old.get(field, []) if c != code]
        updates["excluded_codes"] = list(dict.fromkeys([*old.get("excluded_codes", []), code]))
        updates["recommendation_action"] = "replace"
        updates["_notices"].append(f"已从这次候选和必去要求中移除{matches[0]['name']}。")
    return updates


def _explicit_updates(message, context):
    """Recover unambiguous scalar requests even when the model only chose queries."""
    updates = {}
    budget_receipt = ""
    today = date.fromisoformat(context.get("today") or date.today().isoformat())
    old = {**context.get("conditions", {}), **context.get("multiday", {})}
    try:
        anchor = date.fromisoformat(old.get("trip_date", ""))
    except ValueError:
        anchor = today
    for clause in re.split(r"[，,。；;\n]", message):
        if re.search(r"可能|也许|要不要|或者|也行", clause):
            continue
        span = DATE_RANGE.search(clause)
        if span and not _booking_date_only(clause):
            try:
                year = int(span["year"] or anchor.year)
                month = int(span["month"])
                start = date(year, month, int(span["start"]))
                end_month = int(span["end_month"] or month)
                end = date(year, end_month, int(span["end"]))
                if not span["end_month"] and end < start:
                    end = date(year + int(month == 12), month % 12 + 1, int(span["end"]))
                elif span["end_month"] and end_month < month:
                    end = end.replace(year=year + 1)
                updates.update(trip_date=start.isoformat(), return_date=end.isoformat())
            except ValueError:
                pass
        if "预算" in clause or ("门票" in clause and re.search(r"个人|人.*共", clause)):
            amounts = list(re.finditer(NUMBER, clause))
            people = re.search(r"(" + NUMBER + r")\s*(?:个人|人)", clause)
            total = re.search(r"(?:一共|合计|总共|总计|共)\s*(" + NUMBER + r")", clause)
            if people and total and not re.search(r"酒店|住宿|油费|餐饮|吃住|总花费|旅行总预算", clause):
                count, amount = _number(people[1]), _number(total[1])
                if count > 0 and count == int(count):
                    value = (amount / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                    updates["budget_yuan"] = format(value.normalize(), "f")
                    budget_receipt = f"按 {int(count)} 人门票合计 {amount} 元，折算单人门票预算 {value} 元。"
            elif len(amounts) == 1:
                value = _number(amounts[0].group())
                suffix = clause[amounts[0].end():]
                if suffix.startswith("万"):
                    value *= 10000
                elif suffix.startswith("千"):
                    value *= 1000
                updates["budget_yuan"] = str(value)
        clocks = list(CLOCK.finditer(clause))
        for index, match in enumerate(clocks):
            following = clause[match.end():clocks[index + 1].start() if index + 1 < len(clocks) else len(clause)]
            preceding = clause[:match.start()]
            if re.search(r"出发|出门|启程|走", following):
                field = "depart"
            elif re.search(r"回来|回去|返回|返程|回到|回住宿|截止", following):
                field = "deadline"
            elif re.search(r"返回|返程|最晚|截止", preceding):
                field = "deadline"
            elif re.search(r"出发|出门|启程", preceding):
                field = "depart"
            else:
                continue
            if re.search(r"每天|每日|每晚", clause):
                field = "daily_" + field
            value = _context_clock(match, field, old)
            if value:
                updates[field] = value
        dates = DATE_TEXT.findall(clause)
        if len(dates) == 1 and not span and not _booking_date_only(clause):
            raw = dates[0]
            try:
                if "-" in raw:
                    value = date.fromisoformat(raw)
                else:
                    parts = [int(item) for item in re.findall(r"\d+", raw)]
                    year, month, day = (parts if len(parts) == 3 else
                                        [anchor.year, *parts] if len(parts) == 2 else
                                        [anchor.year, anchor.month, parts[0]])
                    value = date(year, month, day)
                    if len(parts) == 1 and value < anchor and re.search(r"回来|返回|返程|回去", clause):
                        value = date(year + int(month == 12), month % 12 + 1, day)
                returning = bool(re.search(r"回来|返回|返程|回去", clause)) and not re.search(r"出发|出门", clause)
                updates["return_date" if returning else "trip_date"] = value.isoformat()
            except ValueError:
                pass
        relative = re.search(r"(下下周|下周|本周|这周|周|星期|礼拜)([一二三四五六日天])", clause)
        if relative and not _booking_date_only(clause) and (relative[1] in {"下周", "下下周", "本周", "这周"} or re.search(r"出发|回来|返回|返程|回去", clause)):
            weekday = min("一二三四五六日天".index(relative[2]), 6)
            week = 2 if relative[1] == "下下周" else 1 if relative[1] == "下周" else 0
            day = today - timedelta(days=today.weekday()) + timedelta(days=week * 7 + weekday)
            returning = bool(re.search(r"回来|返回|返程|回去", clause)) and not re.search(r"出发|出门", clause)
            if returning:
                departure = date.fromisoformat(updates.get("trip_date") or old.get("departure_date") or anchor.isoformat())
                while day < departure:
                    day += timedelta(days=7)
            elif not week and relative[1] not in {"本周", "这周"} and day < today:
                day += timedelta(days=7)
            updates["return_date" if returning else "trip_date"] = day.isoformat()
    corrections = list(CLOCK.finditer(message))
    if len(corrections) == 2 and re.search(r"不是.+[，,]?\s*是", message):
        first = _clock(corrections[0])
        targets = [field for field in ("depart", "deadline", "daily_depart", "daily_deadline")
                   if field not in context.get("default_fields", []) and old.get(field) and first and int(old[field][:2]) % 12 == int(first[:2]) % 12
                   and old[field][3:5] == first[3:5]]
        if len(targets) == 1:
            updates[targets[0]] = _context_clock(corrections[1], targets[0], old)
        else:
            updates["_uncertain"] = targets or ["depart", "deadline"]
            updates.setdefault("_notices", []).append("你想改出发时间，还是返回时间？其他安排先保留。")
    updates.update(_cancelled_venue_updates(message, context))
    explicit_single_ticket = re.search(r"(?:单人|每人).{0,5}门票|门票.{0,5}(?:单人|每人)", message)
    if not explicit_single_ticket and re.search(r"预算|门票", message) and re.search(r"含住宿|含酒店|包括酒店|油费|旅行总预算|吃住|餐饮", message):
        updates["_uncertain"] = [*updates.get("_uncertain", []), "budget_yuan"]
        updates.pop("budget_yuan", None)
        updates.setdefault("_notices", []).append("这里核算的是单人门票预算，不包含住宿、餐饮和油费。你打算留多少给门票？")
    if budget_receipt and "budget_yuan" in updates:
        updates.setdefault("_notices", []).append(budget_receipt)
    origin = re.search(r"从([^，,。；;]+?)出发", message)
    if origin and context.get("origins"):
        phrase = origin[1]
        supported = [alias for item in context["origins"] for alias in
                     [item["name"], item["code"], *item.get("aliases", [])] if alias]
        if not any(alias in phrase for alias in supported):
            updates.setdefault("_notices", []).append(
                f"{phrase}不在当前可规划的起点资料范围内。当前起点可选：" + "、".join(
                    item.get("aliases", [item["name"]])[0] if item.get("aliases") else item["name"]
                    for item in context["origins"]) + "。请选择起点后再生成。")
            updates["_uncertain"] = ["origin_code"]
    if re.search(r"别太赶|不要太赶|轻松点|轻松一点|放松些", message):
        updates["recommendation_action"] = "relax"
    elif "recommendation_action" not in updates and re.search(r"推荐|帮.*(?:安排|挑|选).*景点|景点.*(?:你|来安排)", message):
        updates["recommendation_action"] = "recommend"
    if re.search(r"只玩一天|只.*一天|单日|当天往返|一日游", message):
        updates["trip_mode"] = "single"
    elif updates.get("return_date") and updates["return_date"] != old.get("trip_date"):
        updates["trip_mode"] = "multiday"
    return updates


def saved_required_all(message):
    for clause in reversed(re.split(r"[，,。；;\n]", message)):
        if re.search(r"(?:收藏|心愿).*(?:全部|全都|都|每个|每处).*(?:必去|必须|一定要去)|(?:全部|所有).*(?:收藏|心愿).*(?:必去|必须|一定要去)", clause):
            return not re.search(r"不必|不用|无需|不需要|不是|不一定|不要|别|取消", clause)
    return False


def read_only_draft_explanation(message):
    """Recognize a complete explanation-only request, never a mixed change."""
    text = re.sub(r"[\s，,。！？?!]", "", message)
    prefix = r"(?:你|请|先|再|能不能|可以|能|帮我|给我|说说|解释|一下)*"
    question = r"为什么(?:要)?(?:这么|这样)(?:安排|规划)(?:吗|呢|呀|吧)?"
    explanation = r"(?:解释|说说)(?:一下)?(?:当前|现在)?的?(?:安排|规划)(?:思路|原因)(?:吗|呢|呀|吧)?"
    return bool(re.fullmatch(prefix + "(?:" + question + "|" + explanation + ")", text))


def normalize_decision(decision, *, message, context):
    if decision.get("error") or context.get("trip_status") == "in_progress":
        return decision
    calls = decision["arguments"]["calls"] if decision["tool"] == "batch" else [decision]
    saved_request = (re.search(r"(?:按|用|根据|把|从).*(?:收藏|心愿).*(?:安排|规划|行程|选|加入)|(?:收藏|心愿).*(?:都|全部).*(?:想去|必去|安排)", message)
                     and not re.search(r"(?:不要|别|不必|不用|不按).{0,3}(?:用|按)?(?:我|我的)?(?:收藏|心愿)", message))
    if saved_request:
        if not any(call["tool"] == "use_saved_places" for call in calls):
            calls = [*calls, {"tool":"use_saved_places", "arguments":{}}]
        saved_calls = []
        for call in calls:
            if call["tool"] == "use_saved_places":
                arguments = dict(call["arguments"])
                if re.search(r"只(?:按|用|从|根据)", message):
                    arguments["mode"] = "replace"
                if saved_required_all(message):
                    arguments["require_all"] = "yes"
                call = {**call,"arguments":arguments}
            saved_calls.append(call)
        calls = saved_calls
        decision = {"tool":"batch", "arguments":{"calls":calls}}
    planning, others = [], []
    for call in calls:
        if call["tool"] in PLANNING_TOOLS and (call["tool"] != "chat" or any(
            key in call["arguments"] for key in (*SCALAR_FIELDS, *LIST_FIELDS, "uncertain_fields")
        )):
            planning.append(call)
        else:
            others.append(call)
    explicit = _explicit_updates(message, context) if planning or CHANGE.search(message) or re.search(r"推荐|没约上|不是.+是|预算|别太赶|轻松点|放松些", message) else {}
    if not planning and not explicit:
        return decision
    old = {**context.get("conditions", {}), **context.get("multiday", {})}
    old.setdefault("departure_date", old.get("trip_date"))
    old["trip_mode"] = "multiday" if context.get("multiday") else "single"
    question = _question(context)
    history = " ".join(item["content"] for item in context.get("conversation", []) if item["role"] == "user")
    patch, uncertain, reply = {}, [], ""
    for call in planning:
        arguments = call["arguments"]
        reply = arguments.get("reply", reply)
        uncertain.extend(uncertain_fields(arguments.get("uncertain_fields")))
        for field, value in arguments.items():
            if field not in (*SCALAR_FIELDS, *LIST_FIELDS):
                continue
            mentioned = _field_cue(field, message)
            if field in ("trip_date", "departure_date", "return_date") and _booking_date_only(message):
                continue
            short_answer = FIELD_LABELS.get(field, "") in question and bool(question)
            if field == "lodging_code":
                short_answer = "住宿" in question
            if field in SCALAR_FIELDS and not mentioned and not short_answer:
                if old.get(field) or not _field_cue(field, history):
                    continue
            if field in LIST_FIELDS and old.get(field) and not mentioned and not short_answer:
                continue
            if field == "interest_tags" and not mentioned:
                continue
            patch[field] = value
    patch.update(explicit)
    forced_uncertain = explicit.pop("_uncertain", [])
    patch.pop("_uncertain", None)
    uncertain = [field for field in dict.fromkeys(uncertain)
                 if field not in explicit and (_field_cue(field, message) or not old.get(field))]
    for field in forced_uncertain:
        patch.pop(field, None)
        if field not in uncertain:
            uncertain.append(field)
    # A trusted current-turn value resolves a model's unnecessary ambiguity flag.
    patch["uncertain_fields"] = uncertain
    if reply:
        patch["reply"] = reply
    mode = patch.get("trip_mode")
    cross_day = mode != "single" and bool(context.get("multiday") or patch.get("return_date") or patch.get("lodging_code"))
    tool = "explain_multiday_request" if cross_day else ("revise_trip" if context.get("trip_status") else "plan_trip")
    if cross_day and patch.get("trip_date"):
        patch["departure_date"] = patch.pop("trip_date")
    normalized = {"tool": tool, "arguments": patch}
    if not others:
        return normalized
    return {"tool": "batch", "arguments": {"calls": [normalized, *others]}}
