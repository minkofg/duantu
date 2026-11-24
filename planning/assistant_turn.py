"""Normalize one conversational turn into a sparse patch and independent queries."""

import math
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
    "excluded_codes", "undated_reservation_codes",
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
DATE_TEXT = re.compile(r"(?:\d{4}-\d{1,2}-\d{1,2}|(?:\d{4}\s*年\s*)?(?:\d{1,2}\s*月\s*)?\d{1,2}\s*[日号])")
DATE_RANGE = re.compile(
    r"(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<start>\d{1,2})\s*[日号]?"
    r"\s*(?:到|至|[—–~～])\s*(?:(?P<end_month>\d{1,2})\s*月\s*)?(?P<end>\d{1,2})\s*[日号]"
)
RETURN_VERB = r"回来|回到|回去|返回|返程|回程|回(?=$|[。！!\s])"
RELATIVE_DAY_OFFSETS = {
    "明天": 1, "后天": 2, "大后天": 3,
    "次日": 1, "隔天": 1, "第二天": 1, "第2天": 1, "第三天": 2, "第3天": 2, "第四天": 3, "第4天": 3,
}
_BOOKING_QUERY = re.compile(r"[？?]|吗|能否|能不能|是否|查一下|查查|查询|查看|还能约|能约到")
_BOOKING_CANCELLATION = re.compile(r"取消(?:了)?[^，,。；;]*预约|预约(?:已|已经)?取消|(?:还)?(?:没有|没|未)(?:预约|约上)(?:成功)?")
CLAUSE_BREAK = re.compile(r"[，,。；;！!\n]|(?<=[？?])")
QUERY = re.compile(r"^(?:(?:请|帮我|顺便|先|再)\s*)*查|^请问|开不开|能不能|能否|是否|"
                   r"(?:多少钱|票价多少|几点开|怎么预约|吗)[？?]?$|[？?]$")
HESITATION = re.compile(r"可能|也许|要不要|或者|也行")
NEGATED_EDIT = re.compile(r"(?:不(?:要|用|必|需要)|别|先不)(?:修改|更改|调整|改|换|取消|加上|移除|删)")
DATE_SIGNAL = re.compile(rf"{DATE_TEXT.pattern}|今天|明天|后天|(?:周|星期|礼拜)[一二三四五六日天]|日期|[一二两三四五六七八九\d]+天")
BOOKING_FIELDS = {"reservation_codes", "reservation_lines", "undated_reservation_codes"}
DATE_FIELDS = {"trip_date", "departure_date", "return_date"}
CLOCK_FIELDS = {"depart", "deadline", "daily_depart", "daily_deadline"}


def _clauses(message):
    return [clause.strip() for clause in CLAUSE_BREAK.split(message) if clause.strip()]


def _is_read_only(clause):
    return bool(QUERY.search(clause) or read_only_draft_explanation(clause))


def _booking_date_only(text):
    if not re.search(r"预约|约好|约到|约在|约了|已约|订票|订到|抢到|入馆日期|参观日期", text):
        return False
    if re.search(rf"出发|出门|启程|{RETURN_VERB}", text):
        return False
    return not (DATE_RANGE.search(text) and re.search(r"出游|自驾|行程|旅游|游玩|在.+玩", text))


def check_single_booking_date(message, state):
    day = state["values"].get("trip_date")
    if state.get("multiday") or not day:
        return
    trip_day = date.fromisoformat(day)
    for clause in re.split(r"[，,。；;\n]", message):
        if (not _booking_date_only(clause) or
                not re.search(r"约(?:到|好|了|在|成功)|预约(?:到|了|是|日期)|已(?:经)?预约|订(?:到|好|了)|抢到", clause) or
                _BOOKING_QUERY.search(clause) or re.search(r"想约|想预约|没|未|取消", clause)):
            continue
        for match in DATE_TEXT.finditer(clause):
            parts = tuple(map(int, re.findall(r"\d+", match[0])))
            if (trip_day.year, trip_day.month, trip_day.day)[-len(parts):] != parts:
                raise InvalidInput(f"请核对预约日期：当前出游日期是 {day}，预约未修改。")


def booking_cancellation(message, state, places):
    """Handle a standalone booking correction without asking the model to infer the scope."""
    if (not _BOOKING_CANCELLATION.search(message) or _BOOKING_QUERY.search(message) or
            re.search(r"不要取消|不取消|取消不了|换|不去|删|去掉|移除|出发|返程|预算|住宿|并且|然后", message)):
        return None
    values = state["values"]
    from .assistant_state import candidate_codes, dated_reservations

    dates = state.get("multiday") or {}
    selected = set(candidate_codes(values))
    names = {place.name: place.code for place in places if place.code in selected}
    subject = _place_stem(message)
    matches = [code for name, code in names.items()
               if name in message or (len(stem := _place_stem(name)) >= 2 and stem in subject)]
    if matches:
        return matches
    if not re.fullmatch(r"(?:我|我们)?(?:都|全都|全部|全部都)?(?:取消预约|(?:还)?(?:没|没有|未)(?:预约|约上)(?:成功)?)(?:了|过|呢)?[。！!\s]*", message):
        return None
    booked = dated_reservations(values, dates).keys() | set(dates.get("undated_reservation_codes", []))
    return list(booked & selected)


def _booking_date_answer(message, context):
    return ((context.get("multiday") or {}).get("undated_reservation_codes")
            and DATE_TEXT.search(message)
            and not re.search(rf"出发|出门|启程|{RETURN_VERB}|出游日期|行程日期", message))


def _place_stem(text):
    return re.sub(r"(?:省|市|风景区|景区|风景名胜区|公园)$", "", text.replace("省", "").replace("市", "")).strip()


def _match_pending_place(subject, pending):
    if not subject:
        return None
    if subject in pending:
        return pending[subject]
    cleaned = _place_stem(subject)
    matches = [
        code for name, code in pending.items()
        if subject in name or name in subject or (cleaned and len(cleaned) >= 2 and (cleaned in _place_stem(name) or _place_stem(name) in cleaned))
    ]
    return matches[0] if len(matches) == 1 else None


def _dated_reservation_updates(message, context):
    from .multiday import MAX_DAYS

    dates = context["multiday"]
    if not dates.get("departure_date") or not dates.get("return_date"):
        return {}
    start, end = (date.fromisoformat(dates[field]) for field in ("departure_date", "return_date"))
    days = [start + timedelta(days=offset) for offset in range(min(MAX_DAYS, (end - start).days + 1))]
    pending = {place["name"]: place["code"] for place in context.get("places", [])
               if place["code"] in dates["undated_reservation_codes"]}
    updates = []
    invalid_dates = []
    has_time = False
    for clause in re.split(r"[，,。；;\n]", message):
        if _BOOKING_QUERY.search(clause) or _BOOKING_CANCELLATION.search(clause):
            continue
        found = list(DATE_TEXT.finditer(clause))
        if len(found) != 1:
            continue
        match = found[0]
        subject = re.sub(r"(?:预约的是|预约在|约在|约的是|是|的)?$", "", clause[:match.start()].strip()).rstrip()
        matched_code = _match_pending_place(subject, pending)
        if matched_code:
            codes = [matched_code]
        elif subject in ("都", "全部", "全部都", "全") or not subject and len(pending) == 1:
            codes = list(pending.values())
        else:
            continue
        parts = tuple(map(int, re.findall(r"\d+", match[0])))
        matches = [day for day in days if (day.year, day.month, day.day)[-len(parts):] == parts]
        if len(matches) == 1:
            updates.extend(f"{matches[0]} {code}" for code in codes)
            has_time |= bool(CLOCK.search(clause[match.end():]))
        else:
            invalid_dates.append(match[0])
    patch = {}
    if updates or invalid_dates:
        patch["reservation_lines"] = list(dict.fromkeys([*dates.get("reservation_lines", []), *updates]))
    if invalid_dates:
        patch["_notices"] = ["请核对预约日期，填写行程日期范围内的具体日期。"]
        if not updates:
            patch["_invalid_booking_date"] = True
    if has_time:
        patch.setdefault("_notices", []).append("已按日期记录预约，具体时段未参与核算。")
    return patch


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
    if len(text) >= 2 and text[-2] in "百千万":
        current *= {"百": 10, "千": 100, "万": 1000}[text[-2]]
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


def normalize_budget_yuan(value):
    """Convert finite numeric budget values to canonical text without coercing bool or non-finite floats."""
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        if not math.isfinite(value):
            return value
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    return value


def question_text(context):
    conversation = context.get("conversation", [])
    last = next((item["content"] for item in reversed(conversation) if item["role"] == "assistant"), "")
    if "还需要" in last:
        return last.rsplit("还需要", 1)[1].split("。", 1)[0]
    return last.splitlines()[-1] if last.endswith(("？", "?")) else ""


_question = question_text


def _context_clock(match, field, old):
    value = _clock(match)
    previous = old.get(field, "")
    if value and not match["period"] and not match["minute"]:
        hour = int(value[:2])
        if previous and hour < 12 and int(previous[:2]) >= 12:
            value = f"{hour + 12:02d}" + value[2:]
        elif field in ("deadline", "daily_deadline") and 5 <= hour <= 11:
            value = f"{hour + 12:02d}" + value[2:]
    return value


def _cancelled_venue_updates(message, context):
    clauses = _clauses(message)
    idx, correction = next(
        ((i, clause) for i, clause in enumerate(clauses)
         if not _BOOKING_QUERY.search(clause) and _BOOKING_CANCELLATION.search(clause)),
        (-1, ""),
    )
    if not correction:
        return {}
    scope_clauses = [correction]
    if idx + 1 < len(clauses) and re.match(r"^(?:再|并|然后|并且|就)?(?:换成|换|不去|去掉|移除)", clauses[idx + 1]):
        scope_clauses.append(clauses[idx + 1])
    scope = "，".join(scope_clauses)
    subject = correction.split("换成", 1)[0]
    old = context.get("conditions", {})
    selected = set(old.get("candidate_codes", []) + old.get("recommended_codes", []) + old.get("must_visit_codes", []))
    places = [p for p in context.get("places", []) if p["code"] in selected]
    matches = [p for p in places if p["name"] in subject] or [p for p in places if any(
        word in p["name"] and word in subject for word in ("美术馆", "博物馆", "动物园", "书院", "公园", "古镇"))]
    if len(matches) != 1:
        if "取消" not in correction and not re.search(r"没约上|未约上", correction):
            return {}
        raise InvalidInput("请告诉我要取消哪处景点的预约，其他预约先保留。")
    code = matches[0]["code"]
    updates = {"_notices": [f"已移除{matches[0]['name']}的预约确认。"]}
    updates["_cancel_reservation_codes"] = [code]
    if re.search(r"换|不去|去掉|移除", scope):
        replacement = re.search(r"换成\s*([^，,。；;！!\n？?]+)", scope)
        replacement_name = re.sub(r"(?:吧|就行|就好了|了)$", "", replacement[1].strip()).strip() if replacement else ""
        replacement_code = (_match_pending_place(replacement_name, {p["name"]: p["code"] for p in context.get("places", [])})
                            if replacement_name else None)
        for field in ("candidate_codes", "recommended_codes", "must_visit_codes", "seed_order"):
            updates[field] = [c for c in old.get(field, []) if c != code]
        excluded = list(dict.fromkeys([*old.get("excluded_codes", []), code]))
        if replacement_code and replacement_code != code:
            updates["candidate_codes"] = list(dict.fromkeys([
                *updates["candidate_codes"], *updates["recommended_codes"], replacement_code,
            ]))
            excluded = [c for c in excluded if c != replacement_code]
            updates["_replacement_code"] = replacement_code
        elif not replacement:
            updates["recommendation_action"] = "replace"
        updates["excluded_codes"] = excluded
        updates["_notices"].append(f"已从这次候选和必去要求中移除{matches[0]['name']}。")
    return updates


def _budget_updates(clause):
    explicit_single = re.search(r"(?:单人|每人).{0,5}门票|门票.{0,5}(?:单人|每人)", clause)
    people = re.search(rf"({NUMBER})\s*(?:个人|人)", clause)
    total = re.search(rf"人\s*的?\s*门票\s*(?:一共|合计|总共|总计|共)\s*({NUMBER})\s*(?:元|块)", clause)
    travel_cost = re.search(r"含住宿|含酒店|包括酒店|油费|旅行总预算|吃住|餐饮", clause)
    if not explicit_single and (travel_cost or people and not total):
        return {"_uncertain": ["budget_yuan"], "_notices": [
            "这里核算的是单人标准成人门票预算。请告诉我每人门票预算，或明确说明几个人的门票一共多少元。",
        ]}
    if people and total:
        count, amount = _number(people[1]), _number(total[1])
        if count > 0 and count == int(count):
            value = (amount / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            return {"budget_yuan": format(value.normalize(), "f"), "_notices": [
                f"按 {int(count)} 人门票合计 {amount} 元，折算单人门票预算 {value} 元。",
            ]}
    if re.search(r"(?:预算.{0,4}(?:不设|不限|取消|清空)|不设上限|(?:不设|清空)预算)", clause):
        return {"budget_yuan": ""}
    amount = re.search(rf"(?:预算|门票)\s*(?:(?:改|调|降|加|设)(?:成|为|到)?|是|就|控制在|上限|[：:])?\s*({NUMBER})([万千wWkK]?)", clause)
    if amount and not re.search(r"[日号人天点]", clause[amount.end():amount.end() + 1]):
        multipliers = {"万": 10000, "w": 10000, "W": 10000, "千": 1000, "k": 1000, "K": 1000, "": 1}
        value = _number(amount[1]) * multipliers[amount[2]]
        return {"budget_yuan": str(int(value)) if value == int(value) else format(value.normalize(), "f")}
    return {}


def _location_updates(clauses, context):
    question = question_text(context)
    pending = set(context.get("pending_fields", ()))
    short_slots = pending & {"origin_code", "lodging_code"}
    if re.search(r"起点|出发地点|出发地", question):
        short_slots.add("origin_code")
    if "住宿" in question:
        short_slots.add("lodging_code")
    updates = {}
    for field, pattern, catalog, label in (
        ("origin_code", r"从\s*(.+?)\s*(?:出发|启程|出门)|(?:起点|出发地(?:点)?)\s*(?:是|在|选|改成|[：:])\s*(.+)", "origins", "起点"),
        ("lodging_code", r"(?:住宿(?:地点|地)?(?:也|就)?(?:在|选|是|改到|改成|[：:])|(?<!回)(?<!回到)住(?!宿)(?:也|就)?(?:在|改到|改成)?)\s*(.+)", "places", "住宿地点"),
    ):
        locations = context.get("origins", [])
        if catalog == "places":
            locations = [*locations, *context.get("places", [])]
        subjects = []
        for clause in clauses:
            match = re.search(pattern, clause)
            if match:
                subjects.append(next(part for part in match.groups() if part))
        if not subjects and len(clauses) == 1 and short_slots == {field}:
            subject = clauses[0]
            if not (CLOCK.search(subject) or DATE_SIGNAL.search(subject)
                    or re.search(r"预算|景点|预约|回复|出发|启程|出门|住在|住宿|加上?|添加|新增|增加|删|去掉|移除|换|不去|不要|改|查|问|推荐|安排|生成|跳过|随缘|只留|保留", subject)):
                subjects.append(subject)
        if not subjects or not locations:
            continue
        subject = re.sub(r"^(?:就在|在|从)|(?:的)?(?:那边|附近|旁边)$", "", subjects[-1].strip()).strip()
        if re.fullmatch(r"(?:早上|上午|下午|晚上|凌晨)?\s*" + CLOCK.pattern, subject):
            continue
        if subject in ("起点", "原起点", "出发地", "原出发地", "同上") and field == "lodging_code":
            if origin := updates.get("origin_code") or context.get("conditions", {}).get("origin_code"):
                updates[field] = origin
            continue
        codes = {p["code"] for p in locations
                 if subject in (p["name"], p["code"], *p.get("aliases", []))
                 or subject == p["name"].removesuffix("附近")}
        if len(codes) == 1:
            updates[field] = codes.pop()
        elif not codes:
            updates.setdefault("_uncertain", []).append(field)
            updates.setdefault("_notices", []).append(f"{subject}不在当前可规划的{label}资料范围内，请选择目录中的地点。")
    return updates


def _combine_updates(updates, additions):
    for field, value in additions.items():
        if field in ("_uncertain", "_notices"):
            updates.setdefault(field, []).extend(value)
        else:
            updates[field] = value


def _named_candidate_updates(clause, context, current=None):
    keep = re.fullmatch(r"(?:就|请)?只(?:保)?留\s*(.+?)(?:就行|就够了|吧)?", clause)
    optional = re.fullmatch(r"(.+?)\s*(?:就|可以)?随缘(?:吧)?", clause)
    add = re.fullmatch(r"(?:再|在|多|还想|我想|帮我|请)?(?:加上?|添加|新增|增加)\s*(?:一个|一处|个|处)?\s*(.+?)(?:吧|呗)?", clause)
    replace = (None if _BOOKING_CANCELLATION.search(clause)
               else re.fullmatch(r"(?:帮我|请)?(?:把|将)?\s*(.+?)\s*(?:替换为|替换成|换成|换为|改为|改成)\s*(.+?)(?:吧|就行|就好了|了)?", clause))
    if not (keep or optional or add or replace):
        return {}
    places = {place["name"]: place["code"] for place in context.get("places", [])}
    conditions = context.get("conditions", {})
    existing = (current or {}).get("candidate_codes")
    if existing is None:
        existing = list(dict.fromkeys([*conditions.get("candidate_codes", []), *conditions.get("recommended_codes", [])]))
    if keep:
        names = re.split(r"\s*[、和跟与及]\s*", keep[1])
        codes = [_match_pending_place(name.strip(), places) for name in names]
        return {"candidate_codes": list(dict.fromkeys(codes))} if all(codes) else {}
    if replace:
        old_code = _match_pending_place(replace[1].strip(), places)
        new_code = _match_pending_place(replace[2].strip(), places)
        if old_code and new_code and old_code != new_code and old_code in existing:
            updated = [new_code if c == old_code else c for c in existing]
            excluded = [c for c in dict.fromkeys([*conditions.get("excluded_codes", []), *(current or {}).get("excluded_codes", []), old_code])
                        if c != new_code]
            return {
                "candidate_codes": list(dict.fromkeys(updated)),
                "excluded_codes": excluded,
                "_preserve_candidates": True,
            }
        return {}
    if add:
        names = re.split(r"\s*[、和跟与及]\s*", add[1])
        codes = [_match_pending_place(name.strip(), places) for name in names]
        if codes and all(codes):
            return {"candidate_codes": list(dict.fromkeys([*existing, *codes])), "_added_codes": codes}
        return {}
    code = _match_pending_place(optional[1].strip(), places)
    if code:
        must_visit = (current or {}).get("must_visit_codes", conditions.get("must_visit_codes", []))
        return {"must_visit_codes": [item for item in must_visit if item != code]}
    return {}


def _explicit_updates(message, context):
    """Recover unambiguous scalar requests even when the model only chose queries."""
    booking_date_answer = _booking_date_answer(message, context)
    booking_message = (bool(re.search(r"预约|约好|约在|约的|约到|订到|抢到", message))
                       and not re.search(rf"出发|出门|启程|{RETURN_VERB}|出游日期|行程日期", message))
    places = {place["name"]: place["code"] for place in context.get("places", [])}
    updates = _dated_reservation_updates(message, context) if booking_date_answer else {}
    today = date.fromisoformat(context.get("today") or date.today().isoformat())
    old = {**context.get("conditions", {}), **context.get("multiday", {})}
    try:
        anchor = date.fromisoformat(old.get("trip_date", ""))
    except ValueError:
        anchor = today
    clauses = _clauses(message)
    costs = [clause for clause in clauses if re.match(r"(?:也|还)?(?:包括|包含|含)", clause)]
    for clause in clauses:
        if HESITATION.search(clause):
            continue
        updates.update(_named_candidate_updates(clause, context, current=updates))
        if re.search(r"预算|门票|不设上限", clause):
            _combine_updates(updates, _budget_updates("，".join([clause, *costs])))
        duration = re.search(rf"(?:就|只)?玩\s*({NUMBER})\s*天", clause)
        if duration:
            count = int(_number(duration[1]))
            if 1 < count <= 366:
                departure = date.fromisoformat(updates.get("trip_date") or old.get("departure_date") or anchor.isoformat())
                updates["return_date"] = (departure + timedelta(days=count - 1)).isoformat()
        delay = re.search(rf"(?:最晚|{RETURN_VERB}|回住宿).*?延后\s*({NUMBER})\s*(小时|分钟)", clause)
        if delay:
            field = "daily_deadline" if re.search(r"回住宿|每天|每日|每晚", clause) else "deadline"
            if previous := old.get(field):
                hour, minute, *seconds = map(int, previous.split(":"))
                shifted = hour * 60 + minute + int(_number(delay[1])) * (60 if delay[2] == "小时" else 1)
                if shifted < 24 * 60:
                    updates[field] = f"{shifted // 60:02d}:{shifted % 60:02d}:{(seconds or [0])[0]:02d}"
        span = DATE_RANGE.search(clause)
        if span and not booking_date_answer and not booking_message and not _booking_date_only(clause):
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
            if re.search(r"每天|每日|每晚|回(?:到)?住宿", clause) and not re.search(r"最后一天|末日|返程", clause):
                field = "daily_" + field
            value = _context_clock(match, field, old)
            if value:
                updates[field] = value
        dates = list(DATE_TEXT.finditer(clause))
        date_prefix = re.sub(r"(?:预约的是|预约在|约在|约的是|是|的)?$", "", clause[:dates[0].start()].strip()).rstrip() if len(dates) == 1 else ""
        if (len(dates) == 1 and not span and not booking_date_answer and not booking_message
                and not _booking_date_only(clause) and not _match_pending_place(date_prefix, places)):
            raw = dates[0][0]
            returning = bool(re.search(RETURN_VERB, clause)) and not re.search(r"出发|出门|启程", clause)
            try:
                if "-" in raw:
                    value = date.fromisoformat(raw)
                else:
                    parts = [int(item) for item in re.findall(r"\d+", raw)]
                    year, month, day = (parts if len(parts) == 3 else
                                        [anchor.year, *parts] if len(parts) == 2 else
                                        [anchor.year, anchor.month, parts[0]])
                    value = date(year, month, day)
                    if len(parts) == 1 and value < anchor and returning:
                        value = date(year + int(month == 12), month % 12 + 1, day)
                    elif len(parts) == 2 and returning and anchor.month == 12 and month == 1:
                        value = value.replace(year=year + 1)
                updates["return_date" if returning else "trip_date"] = value.isoformat()
            except ValueError:
                pass
        weekday_pattern = r"(下下周|下周|本周|这周|周|星期|礼拜)([一二三四五六日天])"
        target = re.split(r"改到|改成|换到|换成", clause)[-1]
        relative = re.search(weekday_pattern, target)
        if relative and not booking_date_answer and not _booking_date_only(clause):
            weekday = min("一二三四五六日天".index(relative[2]), 6)
            week = 2 if relative[1] == "下下周" else 1 if relative[1] == "下周" else 0
            day = today - timedelta(days=today.weekday()) + timedelta(days=week * 7 + weekday)
            returning = bool(re.search(RETURN_VERB, clause)) and not re.search(r"出发|出门|启程", clause)
            if returning:
                departure = date.fromisoformat(updates.get("trip_date") or old.get("departure_date") or anchor.isoformat())
                while day < departure:
                    day += timedelta(days=7)
            elif not week and relative[1] not in {"本周", "这周"} and day < today:
                day += timedelta(days=7)
            updates["return_date" if returning else "trip_date"] = day.isoformat()
        day_word = re.search(r"(大后天|后天|明天|次日|隔天|第[二三四234]天)", clause)
        if day_word and not span and not dates and not relative and not booking_date_answer and not _booking_date_only(clause):
            word = day_word[1]
            returning = bool(re.search(RETURN_VERB, clause[day_word.end():])) or (
                bool(re.search(RETURN_VERB, clause)) and not re.search(r"出发|出门|启程", clause)
            )
            if returning:
                departure_text = updates.get("trip_date") or old.get("departure_date") or old.get("trip_date")
                try:
                    departure = date.fromisoformat(departure_text) if departure_text else anchor
                except ValueError:
                    departure = anchor
                offset = RELATIVE_DAY_OFFSETS[word]
                if word in ("明天", "后天", "大后天"):
                    candidate = today + timedelta(days=offset)
                    value = candidate if candidate > departure else departure + timedelta(days=offset)
                else:
                    value = departure + timedelta(days=offset)
                updates["return_date"] = value.isoformat()
            elif word in ("明天", "后天", "大后天") and re.search(r"出发|出门|启程", clause):
                updates["trip_date"] = (today + timedelta(days=RELATIVE_DAY_OFFSETS[word])).isoformat()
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
    _combine_updates(updates, _cancelled_venue_updates(message, context))
    _combine_updates(updates, _location_updates(_clauses(message), context))
    if re.search(r"别太赶|不要太赶|轻松点|轻松一点|放松些", message):
        updates["recommendation_action"] = "relax"
    elif re.search(r"换(?:一)?(?:个|处)景点", message) and not re.search(r"不要换|别换|不用换", message):
        updates["recommendation_action"] = "replace"
    elif "recommendation_action" not in updates and re.search(r"推荐|帮.*(?:安排|挑|选).*景点|景点.*(?:你|来安排)", message):
        updates["recommendation_action"] = "recommend"
    if re.search(r"只玩一天|只.*一天|单日|当天往返|只.*当天|一日游", message):
        updates["trip_mode"] = "single"
    elif updates.get("return_date") and updates["return_date"] != (updates.get("trip_date") or old.get("trip_date")):
        updates["trip_mode"] = "multiday"
    return updates


def _literal_date_matches(value, clauses, field):
    """Compare the parts the user actually wrote, leaving inferred month/year to the model."""
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        return False
    parts = (day.year, day.month, day.day)
    for clause in clauses:
        if _booking_date_only(clause):
            continue
        span = DATE_RANGE.search(clause)
        if span:
            end = field == "return_date"
            month = span["end_month"] if end and span["end_month"] else span["month"]
            expected = (int(month), int(span["end" if end else "start"]))
            if parts[-2:] == expected:
                return True
            continue
        returning = bool(re.search(RETURN_VERB, clause)) and not re.search(r"出发|出门|启程", clause)
        if returning != (field == "return_date"):
            continue
        for stamp in DATE_TEXT.findall(clause):
            expected = tuple(map(int, re.findall(r"\d+", stamp)))
            if parts[-len(expected):] == expected:
                return True
    return False


def saved_required_all(message):
    for clause in reversed(re.split(r"[，,。；;\n]", message)):
        if re.search(r"(?:收藏|心愿).*(?:全部|全都|都|每个|每处).*(?:必去|必须|一定要去)|(?:全部|所有).*(?:收藏|心愿).*(?:必去|必须|一定要去)", clause):
            return not re.search(r"不必|不用|无需|不需要|不是|不一定|不要|别|取消", clause)
    return False


def read_only_draft_explanation(message):
    """Recognize a complete explanation-only request, never a mixed change."""
    if DATE_SIGNAL.search(message) or CLOCK.search(message):
        return False
    text = re.sub(r"[\s，,。！？?!]", "", message)
    if re.search(r"(?:改成|改为|换成|换到|换个|调整|调成|设为|删掉|删除|去掉|移除|加上|新增|跳过|不去了|查一下|查查|查询|预算|出发|回来|回到|返回|返程|回程|住在|住宿|必去|随缘|预约|\d+\s*[元块])", text):
        return False
    prefix = r"(?:你|请|先|再|能不能|可以|能|帮我|给我|说说|解释|问一下|想问一下|一下)*"
    clauses = _clauses(message)
    if len(clauses) > 1 and not all(re.fullmatch(prefix, re.sub(r"[\s，,。！？?!]", "", clause)) for clause in clauses[:-1]):
        return False
    suffix = r"(?:吗|呢|呀|吧|啊)?"
    question = r"为什么(?:要)?(?:这么|这样|按这个顺序)?(?:安排|规划|排|排序|选|推荐)(?:这几个|这些|这个)?(?:景点|路线|顺序)?"
    stop_reason = r"为什么(?:把|将).{1,24}?(?:排|放|挪|调|安排)(?:在|到)?(?:第[一二三四五六七八九\d]+站?|最前面?|前面?|最后面?|后面?|中间)"
    order_reason = r"为什么(?:先去|最后去|先安排|后安排|没安排|不安排|没选|不选|选了|推荐了).{1,24}"
    explanation = r"(?:解释|说说)(?:一下)?(?:当前|现在|目前)?的?(?:安排|规划|顺序|路线)?(?:思路|原因)"
    return bool(re.fullmatch(
        prefix + "(?:" + "|".join((question, stop_reason, order_reason, explanation)) + ")" + suffix,
        text,
    ))


def _scope_limits(clauses, writable, context, explicit):
    """Keep facts from questions, booking clauses and unrelated time slots out of patches."""
    blocked = set()
    booking_answers = [clause for clause in writable if _booking_date_answer(clause, context)]
    dates = [clause for clause in writable if DATE_SIGNAL.search(clause)
             and clause not in booking_answers and not _booking_date_only(clause)]
    if not dates and any(DATE_SIGNAL.search(clause) for clause in clauses):
        blocked.update(DATE_FIELDS)
    elif dates and all(re.search(RETURN_VERB, clause) and not re.search(r"出发|启程|出门", clause)
                       and not DATE_RANGE.search(clause) for clause in dates):
        blocked.update(("trip_date", "departure_date"))
    clocks = [clause for clause in writable if CLOCK.search(clause)]
    if not clocks and (any(field in explicit for field in ("origin_code", "lodging_code"))
                       or any(CLOCK.search(clause) for clause in clauses)
                       or any(re.search(r"住在|住宿|起点|从.+出发", clause) for clause in writable)):
        blocked.update(CLOCK_FIELDS)
    elif clocks:
        if all(re.search(r"最后一天|末日|返程", clause) for clause in clocks):
            blocked.update(("daily_depart", "daily_deadline"))
        if all(re.search(r"每天|每日|每晚|回(?:到)?住宿", clause) for clause in clocks):
            blocked.update(("depart", "deadline"))
    booking_clauses = [clause for clause in clauses if re.search(r"约|订票|抢票", clause)]
    if booking_clauses and all(
            clause not in writable or _BOOKING_QUERY.search(clause)
            or (_BOOKING_CANCELLATION.search(clause) and not re.search(r"换成|另.+已约", clause))
            for clause in booking_clauses):
        blocked.update(BOOKING_FIELDS)
    elif len(writable) != len(clauses) and not booking_answers and not any(
            re.search(r"约|订票|抢票", clause) for clause in writable):
        blocked.update(BOOKING_FIELDS)
    return blocked


def _capability_notices(clauses, *, executing):
    notices = []
    if any(re.search(r"坐|乘|改用|换成|换乘|想用|路线|规划", clause)
           and re.search(r"地铁|公交|公共交通|打车", clause) for clause in clauses):
        notices.append("当前仅支持自驾路线规划，暂不支持地铁、公交等公共交通。")
    if any(re.search(r"儿童票|学生票|老人票|优惠票|家庭票|多人票|成人和儿童|成人票.{0,8}儿童", clause)
           for clause in clauses):
        notices.append("当前仅核算单人标准成人门票，暂不支持多人或不同票种混合核算。")
    if executing and any(re.search(r"重排|(?:挪|移|调|放|换|排)(?:在|到)最后|最后再去", clause) for clause in clauses):
        notices.append("执行中暂不支持重排剩余景点顺序，已保留当前站点。")
    return notices


def _attach_notices(decision, notices):
    if not notices:
        return decision
    arguments = decision["arguments"]
    merged = list(dict.fromkeys([*arguments.get("_notices", []), *notices]))
    return {**decision, "arguments": {**arguments, "_notices": merged}}


def normalize_decision(decision, *, message, context):
    if decision.get("error"):
        return decision
    clauses = _clauses(message)
    executing = context.get("trip_status") == "in_progress"
    notices = _capability_notices(clauses, executing=executing)
    if decision.get("discarded_tools"):
        return _attach_notices(decision, notices)
    calls = decision["arguments"]["calls"] if decision["tool"] == "batch" else [decision]
    writable = [clause for clause in clauses if not (_is_read_only(clause) or NEGATED_EDIT.search(clause))]
    boundary_only = writable and all(_capability_notices([clause], executing=executing) for clause in writable)
    read_only = not writable or read_only_draft_explanation(message)
    if read_only or boundary_only or executing and notices:
        queries = [call for call in calls if call["tool"] in ("find_places", "find_trips")]
        if queries and not read_only_draft_explanation(message):
            result = queries[0] if len(queries) == 1 else {"tool": "batch", "arguments": {"calls": queries}}
            return _attach_notices(result, notices)
        reply = next((call["arguments"].get("reply") for call in calls
                      if call["tool"] == "chat" and set(call["arguments"]) == {"reply"}), None)
        return {**decision, "tool": "chat", "arguments": {"reply": " ".join(notices) or reply or "已有安排保持原样。"}}
    if executing:
        return decision
    edit_text = "，".join(writable)
    saved_request = (re.search(r"(?:按|用|根据|把|从).*(?:收藏|心愿).*(?:安排|规划|行程|选|加入)|(?:收藏|心愿).*(?:都|全部).*(?:想去|必去|安排)", edit_text)
                     and not re.search(r"(?:不要|别|不必|不用|不按).{0,3}(?:用|按)?(?:我|我的)?(?:收藏|心愿)", edit_text))
    if saved_request:
        if not any(call["tool"] == "use_saved_places" for call in calls):
            calls = [*calls, {"tool":"use_saved_places", "arguments":{}}]
        saved_calls = []
        for call in calls:
            if call["tool"] == "use_saved_places":
                arguments = dict(call["arguments"])
                if re.search(r"只(?:按|用|从|根据)", edit_text):
                    arguments["mode"] = "replace"
                if saved_required_all(edit_text):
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
    explicit = _explicit_updates(edit_text, context)
    if notices:
        explicit.setdefault("_notices", []).extend(notices)
        if re.search(r"儿童票|学生票|老人票|优惠票|家庭票|多人票", edit_text):
            explicit.setdefault("_uncertain", []).append("budget_yuan")
    if not planning and not explicit:
        return decision
    old = {**context.get("conditions", {}), **context.get("multiday", {})}
    old.setdefault("departure_date", old.get("trip_date"))
    blocked = _scope_limits(clauses, writable, context, explicit)
    if explicit.get("_invalid_booking_date"):
        blocked.update(BOOKING_FIELDS)
    if HESITATION.search(edit_text) and not any(not HESITATION.search(clause) for clause in writable):
        blocked.update((*SCALAR_FIELDS, *LIST_FIELDS))
    patch, uncertain, reply = {}, [], ""
    for call in planning:
        arguments = call["arguments"]
        reply = arguments.get("reply", reply)
        uncertain.extend(uncertain_fields(arguments.get("uncertain_fields")))
        for field, value in arguments.items():
            if field not in (*SCALAR_FIELDS, *LIST_FIELDS) or field in blocked:
                continue
            if field == "budget_yuan":
                value = normalize_budget_yuan(value)
                if isinstance(value, bool) or (isinstance(value, float) and not math.isfinite(value)):
                    continue
            if field in CLOCK_FIELDS and isinstance(value, str) and re.fullmatch(r"\d{2}:\d{2}", value):
                value += ":00"
            patch[field] = value
    forced_uncertain = explicit.pop("_uncertain", [])
    replacement_code = explicit.pop("_replacement_code", None)
    preserve_candidates = explicit.pop("_preserve_candidates", False)
    added_codes = explicit.pop("_added_codes", [])
    if "trip_date" in explicit and "departure_date" in patch:
        patch.setdefault("trip_date", patch.pop("departure_date"))
    for field, value in explicit.items():
        # Default a previously unset, unqualified return hour to evening.
        supplied = patch.get(field)
        default_evening = (field in ("deadline", "daily_deadline")
                           and (not old.get(field) or re.search(r"改|调|换", edit_text))
                           and isinstance(supplied, str) and re.fullmatch(r"0[5-9]:\d{2}:\d{2}|1[01]:\d{2}:\d{2}", supplied)
                           and value == f"{int(supplied[:2]) + 12:02d}" + supplied[2:])
        exact = (field in ("budget_yuan", "trip_mode") or field in CLOCK_FIELDS and any(
            match["period"] or match["minute"] for match in CLOCK.finditer(edit_text)))
        wrong_date_role = (field in DATE_FIELDS and _literal_date_matches(value, writable, field)
                           and not _literal_date_matches(supplied, writable, field))
        if field == "candidate_codes" and preserve_candidates:
            excluded = set(explicit.get("excluded_codes", [])) | set(patch.get("excluded_codes", []))
            patch[field] = list(dict.fromkeys([code for code in [*value, *(supplied or [])] if code not in excluded]))
        elif field not in patch or supplied in (None, "", old.get(field)) or exact or default_evening or wrong_date_role:
            patch[field] = value
        elif field == "candidate_codes" and added_codes:
            patch[field] = list(dict.fromkeys([*supplied, *added_codes]))
    if replacement_code and "candidate_codes" in patch:
        removed = set(explicit.get("excluded_codes", []))
        candidates = [code for code in patch["candidate_codes"] if code not in removed]
        if replacement_code not in candidates:
            candidates.append(replacement_code)
        patch["candidate_codes"] = list(dict.fromkeys(candidates))
        if "excluded_codes" in patch:
            patch["excluded_codes"] = [code for code in patch["excluded_codes"] if code != replacement_code]
    uncertain = [field for field in dict.fromkeys(uncertain)
                 if field not in explicit and (field not in blocked or HESITATION.search(edit_text))]
    for field in forced_uncertain:
        patch.pop(field, None)
        if field not in uncertain:
            uncertain.append(field)
    # A trusted current-turn value resolves a model's unnecessary ambiguity flag.
    patch["uncertain_fields"] = uncertain
    if reply:
        patch["reply"] = reply
    mode = patch.get("trip_mode")
    lodging_pending = "lodging_code" in forced_uncertain and not context.get("trip_status")
    cross_day = mode != "single" and bool(mode == "multiday" or context.get("multiday")
                                         or patch.get("return_date") or patch.get("lodging_code") or lodging_pending)
    tool = "explain_multiday_request" if cross_day else ("revise_trip" if context.get("trip_status") else "plan_trip")
    if cross_day and patch.get("trip_date"):
        patch.setdefault("departure_date", patch.pop("trip_date"))
    normalized = {"tool": tool, "arguments": patch}
    if not others:
        return normalized
    return {"tool": "batch", "arguments": {"calls": [normalized, *others]}}
