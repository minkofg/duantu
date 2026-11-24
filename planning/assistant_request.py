"""Fit the actual assistant request within the existing adapter input budget."""
from copy import deepcopy
from dataclasses import dataclass
import json

from aiadapter.client import chat_payload, serialized_payload_bytes
from .assistant_state import reservation_row
from .assistant_turn import question_text
from .errors import InvalidInput


class RequestCapacityError(Exception):
    pass


@dataclass(frozen=True)
class AssistantRequest:
    messages: list
    tools: list
    input_bytes: int
    history_messages_removed: int


def compact_tool_definitions(tools):
    """Keep every contract; describe shared planning fields once in plan_trip."""
    canonical = next((tool["function"]["parameters"]["properties"] for tool in tools
                      if tool["function"]["name"] == "plan_trip"), {})
    result = deepcopy(tools)
    for original, compact in zip(tools, result):
        if original["function"]["name"] == "plan_trip":
            continue
        for name, specification in original["function"]["parameters"]["properties"].items():
            if specification == canonical.get(name):
                compact["function"]["parameters"]["properties"][name].pop("description", None)
    return result


def _protected_codes(frame):
    codes = set()
    conditions = frame.get("conditions") or {}
    for key in (
        "candidate_codes", "must_visit_codes", "recommended_codes",
        "reservation_codes", "seed_order", "excluded_codes", "rest_node_codes",
    ):
        codes.update(conditions.get(key) or ())
    multiday = frame.get("multiday") or {}
    if multiday.get("lodging_code"):
        codes.add(multiday["lodging_code"])
    codes.update(multiday.get("undated_reservation_codes") or ())
    for line in multiday.get("reservation_lines") or ():
        try:
            _, code, _ = reservation_row(line)
            codes.add(code)
        except InvalidInput:
            continue
    recent = frame.get("recent_query_result")
    if isinstance(recent, list):
        codes.update(item["code"] for item in recent if isinstance(item, dict) and item.get("code"))
    elif isinstance(recent, str):
        for place in frame.get("places") or ():
            code = place.get("code")
            name = place.get("name")
            if (code and code in recent) or (name and name in recent):
                codes.add(code)
    execution = frame.get("execution") or {}
    for key in ("remaining_order", "completed_codes", "departed_codes"):
        codes.update(execution.get(key) or ())
    for key in ("active_place_code", "reported_location_code"):
        if execution.get(key):
            codes.add(execution[key])
    return codes


def _dedupe_recent_query(frame):
    recent = frame.get("recent_query_result")
    if isinstance(recent, list):
        deduped = []
        seen = set()
        for item in reversed(recent):
            if not isinstance(item, dict):
                continue
            key = (item.get("code"), item.get("day"))
            if key in seen:
                continue
            seen.add(key)
            deduped.append({
                k: item[k] for k in ("code", "name", "day", "hours", "ticket_cents", "reservation")
                if k in item
            })
        deduped.reverse()
        frame["recent_query_result"] = deduped
    elif isinstance(recent, str):
        parts = [part.strip() for part in recent.split("。") if part.strip()]
        if len(parts) > 1:
            unique = list(dict.fromkeys(reversed(parts)))
            unique.reverse()
            frame["recent_query_result"] = "。".join(unique) + "。"


def _strip_duplicate_query_text(history, frame):
    if not history:
        return history
    recent = frame.get("recent_query_result")
    markers = set()
    if isinstance(recent, list):
        for item in recent:
            if isinstance(item, dict) and item.get("name"):
                markers.add(item["name"])
    elif isinstance(recent, str) and recent:
        markers.add(recent[:12])
    cleaned = []
    for item in history:
        if item.get("role") != "assistant":
            cleaned.append(item)
            continue
        lines = [
            line for line in item.get("content", "").splitlines()
            if not line.startswith("刚才的查询结果：") and not (
                markers and "成人门票" in line and any(marker in line for marker in markers)
            )
        ]
        content = "\n".join(lines).strip()
        if content:
            cleaned.append({**item, "content": content})
    return cleaned


def build_request(*, instructions, context, message, config, tools):
    """Prune by fixed priority while keeping conditions, clarification target, and latest query evidence."""
    compact_tools = compact_tool_definitions(tools)
    history = list(context.get("conversation", []))
    clarification = context.get("clarification_target") or question_text(context)
    frame = deepcopy({
        key: value for key, value in context.items()
        if key not in {"conversation", "tools"} and not (history and key == "recent_messages")
    })
    if clarification:
        frame.setdefault("clarification_target", clarification)

    user = {"role": "user", "content": message}

    def make_system():
        return {
            "role": "system",
            "content": instructions + "\n当前条件与可用资料\n" + json.dumps(
                frame, ensure_ascii=False, separators=(",", ":")
            ),
        }

    def size(msgs):
        return serialized_payload_bytes(chat_payload(
            model=config.model_id,
            messages=msgs,
            max_tokens=config.max_output_tokens,
            tools=compact_tools,
            tool_choice="required",
        ))

    def fits(msgs):
        return size(msgs) <= config.max_input_bytes

    # Priority 1: Drop older conversation history (oldest complete turn first, keeping newest turn to try query-dedupe first).
    original_count = len(history)
    def _drop_oldest_turn(items):
        end = 1
        if items[0].get("role") == "user":
            while end < len(items) and items[end].get("role") != "user":
                end += 1
        return items[end:]

    def _turn_count(items):
        return sum(1 for item in items if item.get("role") == "user") or (1 if items else 0)

    while _turn_count(history) > 1 and not fits([make_system(), *history, user]):
        history = _drop_oldest_turn(history)

    # Priority 2: Drop old/duplicate query text and redundant recent_messages before dropping newest turn or catalog.
    if not fits([make_system(), *history, user]):
        if history:
            history = _strip_duplicate_query_text(history, frame)
        if not fits([make_system(), *history, user]) and "recent_messages" in frame:
            while frame.get("recent_messages") and not fits([make_system(), *history, user]):
                frame["recent_messages"].pop(0)
            if not frame.get("recent_messages"):
                frame.pop("recent_messages", None)
        if not fits([make_system(), *history, user]) and "recent_query_result" in frame:
            _dedupe_recent_query(frame)

    while history and not fits([make_system(), *history, user]):
        history = _drop_oldest_turn(history)
    removed = original_count - len(history)

    # Priority 3: Compress non-candidate catalog redundancy (tags/metadata first, then drop non-candidates).
    if not fits([make_system(), *history, user]) and isinstance(frame.get("places"), list):
        protected = _protected_codes(frame)
        for drop_keys in (("tags",), ("ticket_cents", "reservation")):
            if fits([make_system(), *history, user]):
                break
            for item in frame["places"]:
                if item.get("code") not in protected:
                    for key in drop_keys:
                        item.pop(key, None)
        if not fits([make_system(), *history, user]):
            kept = [item for item in frame["places"] if item.get("code") in protected]
            extra = [item for item in frame["places"] if item.get("code") not in protected]
            frame["places"] = [*kept, *extra]
            while extra and not fits([make_system(), *history, user]):
                extra.pop()
                frame["places"] = [*kept, *extra]

    # Restore short assistant clarification turn if history was emptied and capacity allows.
    if removed and not history and clarification:
        clarification_msg = {"role": "assistant", "content": clarification}
        if fits([make_system(), clarification_msg, user]):
            history = [clarification_msg]

    messages = [make_system(), *history, user]
    total_bytes = size(messages)
    if total_bytes > config.max_input_bytes:
        raise RequestCapacityError("Required context and current message exceed the request capacity")
    return AssistantRequest(messages, compact_tools, total_bytes, removed)
