"""严格类型校验：模型输出必须落在白名单字段与合法取值内。

拒绝未知字段、非法 ID、越界数值；歧义与缺失交给上层追问，不猜。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

from .errors import AiSchemaError

SOD_MAX = 86400
MAX_SUGGESTIONS = 3

#: 条件 patch 允许出现的字段（白名单）
PATCH_FIELDS = frozenset(
    {
        "date",
        "origin",
        "depart_sod",
        "deadline_sod",
        "budget_cents",
        "candidates",
        "must_visit",
        "interest_tags",
        "rest_intervals",
        "reservations",
    }
)

#: 明确表示「清空」的取值（与「省略」区分）
CLEAR_VALUES = (None, "", (), [])


def is_clear(value) -> bool:
    """判断是否为「显式清空」；注意与「字段省略」区分。"""

    return value is None or value == "" or value == [] or value == ()


@dataclass(frozen=True)
class ConditionPatch:
    patch: dict = field(default_factory=dict)
    cleared: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()
    reply: str = ""
    raw_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateOrder:
    order: tuple[str, ...]
    reason: str = ""


@dataclass(frozen=True)
class Suggestion:
    items: tuple[CandidateOrder, ...]
    truncated: bool = False
    dropped: int = 0
    reply: str = ""


def _require_date(value) -> str:
    """真实日历校验：格式与日期都合法才接受。"""

    if not isinstance(value, str) or len(value) != 10 or value[4] != "-" or value[7] != "-":
        raise AiSchemaError("date 必须是 YYYY-MM-DD。", got=repr(value))
    try:
        datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise AiSchemaError(f"date 不是真实存在的日期：{value}", got=value) from exc
    return value


def _require_mapping(payload, label: str) -> dict:
    if not isinstance(payload, dict):
        raise AiSchemaError(f"{label} 必须是 JSON 对象。", got=type(payload).__name__)
    return payload


def _require_int(value, label: str, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AiSchemaError(f"{label} 必须是整数。", got=repr(value))
    if not low <= value <= high:
        raise AiSchemaError(f"{label} 必须在 {low} 到 {high} 之间。", got=value)
    return value


def _require_str_list(value, label: str, *, allowed: set[str] | None = None) -> list[str]:
    if not isinstance(value, list):
        raise AiSchemaError(f"{label} 必须是字符串数组。", got=type(value).__name__)
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise AiSchemaError(f"{label} 里存在非字符串或空值。", got=repr(item))
        code = item.strip()
        if allowed is not None and code not in allowed:
            raise AiSchemaError(f"{label} 里出现未知标识：{code}", unknown_code=code)
        items.append(code)
    if len(set(items)) != len(items):
        raise AiSchemaError(f"{label} 里出现重复项。", items=items)
    return items


def parse_condition_patch(payload, *, allowed_ids: set[str]) -> ConditionPatch:
    """校验条件 patch：白名单字段 + 类型/范围/ID 检查。"""

    data = _require_mapping(payload, "模型输出")
    raw_patch = data.get("patch", {})
    if raw_patch in (None, ""):
        raw_patch = {}
    patch_in = _require_mapping(raw_patch, "patch")

    unknown = sorted(set(patch_in) - PATCH_FIELDS)
    if unknown:
        raise AiSchemaError("patch 里出现未允许的字段：" + "、".join(unknown), fields=unknown)

    patch: dict = {}
    cleared: list[str] = []

    for key, value in patch_in.items():
        if is_clear(value) and key in {"candidates", "must_visit", "interest_tags", "rest_intervals", "reservations"}:
            cleared.append(key)
            patch[key] = []
            continue
        if key == "date":
            patch[key] = _require_date(value)
        elif key == "origin":
            patch[key] = _require_str_list([value], "origin", allowed=allowed_ids)[0]
        elif key in {"depart_sod", "deadline_sod"}:
            patch[key] = _require_int(value, key, low=0, high=SOD_MAX - 1)
        elif key == "budget_cents":
            patch[key] = _require_int(value, "budget_cents", low=0, high=10_000_000)
        elif key in {"candidates", "must_visit", "interest_tags", "reservations"}:
            patch[key] = _require_str_list(value, key, allowed=allowed_ids if key in {"candidates", "must_visit", "reservations"} else None)
        elif key == "rest_intervals":
            if not isinstance(value, list):
                raise AiSchemaError("rest_intervals 必须是数组。", got=type(value).__name__)
            intervals: list[list[int]] = []
            for item in value:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise AiSchemaError("rest_intervals 每一项必须是 [开始秒, 结束秒]。", got=repr(item))
                start = _require_int(item[0], "休息开始", low=0, high=SOD_MAX - 1)
                # 半开区间允许结束于次日零点；开始时刻仍必须属于当天。
                end = _require_int(item[1], "休息结束", low=1, high=SOD_MAX)
                if start >= end:
                    raise AiSchemaError("休息区间必须满足开始早于结束。", start=start, end=end)
                intervals.append([start, end])
            intervals.sort(key=lambda entry: (entry[0], entry[1]))
            patch[key] = intervals
        else:  # pragma: no cover - 白名单已拦截
            raise AiSchemaError(f"未支持的字段：{key}")

    if "must_visit" in patch and "candidates" in patch:
        outside = sorted(set(patch["must_visit"]) - set(patch["candidates"]))
        if outside:
            raise AiSchemaError("必去景点必须来自候选清单：" + "、".join(outside), codes=outside)
    if "depart_sod" in patch and "deadline_sod" in patch and patch["depart_sod"] > patch["deadline_sod"]:
        raise AiSchemaError("出发时刻不能晚于返程截止时刻。")

    questions_raw = data.get("questions", [])
    if questions_raw in (None, ""):
        questions_raw = []
    if not isinstance(questions_raw, list):
        raise AiSchemaError("questions 必须是字符串数组。")
    questions = tuple(str(item).strip() for item in questions_raw if str(item).strip())

    return ConditionPatch(
        patch=patch,
        cleared=tuple(sorted(cleared)),
        questions=questions,
        reply=str(data.get("reply", "") or ""),
        raw_keys=tuple(sorted(patch_in)),
    )


def parse_candidate_order(
    payload,
    *,
    allowed_ids: set[str],
    require_must_visit: set[str] | None = None,
    allow_empty: bool = False,
) -> CandidateOrder:
    """校验一条候选顺序：ID 必须来自候选集、不得重复、必去必须包含。

    `allow_empty=True` 时允许空顺序（仅返程的剩余任务：无当前活动且必去已完成）；
    空顺序是否成立最终由统一核算裁定，适配层不代替核算下结论。
    """

    data = _require_mapping(payload, "模型输出")
    order = _require_str_list(data.get("order", []), "order", allowed=allowed_ids)
    if not order and not (allow_empty and not (require_must_visit or set())):
        raise AiSchemaError("order 不能为空。", code="EMPTY_ORDER")
    missing = sorted((require_must_visit or set()) - set(order))
    if missing:
        raise AiSchemaError("必去景点未包含：" + "、".join(missing), code="MUST_VISIT_MISSING", missing=missing)
    return CandidateOrder(order=tuple(order), reason=str(data.get("reason", "") or ""))


def parse_suggestion(payload, *, allowed_ids: set[str]) -> Suggestion:
    """独立建议：最多 3 条；超出则明确截断并留诊断。"""

    data = _require_mapping(payload, "模型输出")
    items_raw = data.get("items", [])
    if not isinstance(items_raw, list):
        raise AiSchemaError("items 必须是数组。")
    items: list[CandidateOrder] = []
    dropped = 0
    for item in items_raw:
        if len(items) >= MAX_SUGGESTIONS:
            dropped += 1
            continue
        try:
            items.append(parse_candidate_order(item, allowed_ids=allowed_ids))
        except AiSchemaError:
            dropped += 1
    if not items:
        raise AiSchemaError("建议里没有可用候选。", code="NO_USABLE_SUGGESTION")
    return Suggestion(
        items=tuple(items),
        truncated=dropped > 0,
        dropped=dropped,
        reply=str(data.get("reply", "") or ""),
    )


__all__ = [
    "CLEAR_VALUES",
    "is_clear",
    "MAX_SUGGESTIONS",
    "PATCH_FIELDS",
    "CandidateOrder",
    "ConditionPatch",
    "Suggestion",
    "parse_candidate_order",
    "parse_condition_patch",
    "parse_suggestion",
]
