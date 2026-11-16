"""Fit the actual assistant request within the existing adapter input budget."""
from copy import deepcopy
from dataclasses import dataclass
import json

from .assistant_turn import _question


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


def build_request(*, instructions, context, message, config, tools):
    """Drop only wire history, never canonical conditions or persisted chat turns."""
    compact_tools = compact_tool_definitions(tools)
    tools_bytes = len(json.dumps(compact_tools, ensure_ascii=False).encode("utf-8"))
    history = list(context.get("conversation", []))
    frame = {key: value for key, value in context.items() if key not in {"conversation", "tools"}
             and not (history and key == "recent_messages")}
    system = {"role": "system", "content": instructions + "\n当前条件与可用资料\n" + json.dumps(
        frame, ensure_ascii=False, separators=(",", ":"))}
    user = {"role": "user", "content": message}

    def size(messages):
        return config.message_bytes(messages) + tools_bytes

    if size([system, user]) > config.max_input_bytes:
        raise RequestCapacityError("Required context and current message exceed the request capacity")
    original_count = len(history)
    while history and size([system, *history, user]) > config.max_input_bytes:
        # Remove one complete oldest turn, rather than cutting arbitrary characters.
        end = 1
        if history[0].get("role") == "user":
            while end < len(history) and history[end].get("role") != "user":
                end += 1
        history = history[end:]
    removed = original_count - len(history)
    if removed and not history:
        question = _question(context)
        if question:
            clarification = {"role": "assistant", "content": question}
            if size([system, clarification, user]) <= config.max_input_bytes:
                history = [clarification]
    messages = [system, *history, user]
    return AssistantRequest(messages, compact_tools, size(messages), removed)
