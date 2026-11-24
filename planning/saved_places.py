"""Import an owner's saved places into a draft without changing the collection."""
from .models import CandidateEntry
from .errors import InvalidInput


def saved_codes(user):
    if not user.is_authenticated:
        return set()
    return set(CandidateEntry.objects.filter(owner=user).values_list("place__code", flat=True))


def use_saved_places(*, owner, state, catalog, mode="append", require_all=False):
    from . import assistant_tools as tools
    from .assistant_state import merge_constraints

    if mode not in {"append", "replace"}:
        raise InvalidInput("请选择加入或替换本次候选。")
    entries = list(CandidateEntry.objects.filter(owner=owner).select_related("place", "place__dataset"))
    if not entries:
        return ["你还没有收藏景点。可以先去发现景点收藏，或直接告诉我想去哪里。"]
    available = {p.code: p for p in catalog.get("attractions", []) if p.is_enabled and p.planning_allowed}
    before = state["values"]
    excluded = set(before.get("excluded_codes", []))
    dates = state.get("multiday", {})
    lodging = dates.get("lodging_code")
    selected = [entry.place.code for entry in entries
                if entry.place.code in available and entry.place.code not in excluded and entry.place.code != lodging]
    if before.get("reservation_preference") == "not_required":
        compatible = [code for code in selected if tools.reservation_requirement(available[code].version) == "not_required"]
        if require_all and compatible != selected:
            raise InvalidInput("收藏中有需要预约或规则待核实的景点，请先确认是否保留这次的免预约要求。")
        selected = compatible
    names = {entry.place.code: entry.place.name for entry in entries}
    if not selected:
        return ["这些收藏当前没有可加入本次规划的景点；可以调整本次选择，或收藏其他景点。"]
    # A bookmark's legacy is_must_visit flag is deliberately not consulted.
    required = list(before.get("must_visit_codes", []))
    if require_all:
        required = list(dict.fromkeys([*required, *selected]))
    current = tools.chat_values(before).get("candidate_codes", []) if mode == "append" else []
    candidates = list(dict.fromkeys([*current, *required, *selected]))
    patch = {"candidate_codes": candidates, "recommended_codes": [], "must_visit_codes": required,
             "seed_order": [code for code in before.get("seed_order", []) if code in candidates]}
    updated, applied = tools.plan_suggestion(patch, before, catalog)
    updated_state = {**state, "values": updated, "assisted": True, "show_conditions": True}
    if dates:
        updated_state["multiday"] = dict(dates)
    released = merge_constraints(state, updated_state, catalog, applied)
    state.update(updated_state)
    state.pop("pending", None)
    imported = [code for code in selected if code in tools.chat_values(updated).get("candidate_codes", [])]
    notes = [f"已把 {len(imported)} 处收藏加入本次候选：" + "、".join(names[code] for code in imported) + "。"]
    if require_all and imported:
        notes.append("已按本次要求将这些景点设为必去。")
    retained = [code for code in required if code not in selected]
    if mode == "replace" and retained:
        notes.append("同时保留本次已指定的必去景点：" + "、".join(available[code].name for code in retained if code in available) + "。")
    skipped = [entry.place.name for entry in entries if entry.place.code not in imported]
    if skipped:
        notes.append("本次未加入：" + "、".join(skipped) + "（当前不可规划、资料组不符，或这次已排除）。")
    return [*notes, *released]
