"""将助手请求控制在适配器输入字节上限内。"""
from copy import deepcopy
from dataclasses import dataclass
import json


class RequestCapacityError(Exception):
    pass


@dataclass(frozen=True)
class AssistantRequest:
    messages: list
    tools: list
    input_bytes: int
    history_messages_removed: int


def compact_tool_definitions(tools):
    """保持工具协议结构完整，将共享字段说明收口到系统提示词中。

    在副本上精简描述文本，确保压缩后的 Schema 与原协议行为一致且不产生字典共享副作用。
    """
    canonical = next((tool["function"]["parameters"]["properties"] for tool in tools
                      if tool["function"]["name"] == "update_plan"), {})
    result = deepcopy(tools)
    for original, compact in zip(tools, result):
        for name, specification in original["function"]["parameters"]["properties"].items():
            contract = {key: value for key, value in specification.items() if key != "description"}
            shared = {key: value for key, value in canonical.get(name, {}).items() if key != "description"}
            if contract == shared:
                compact["function"]["parameters"]["properties"][name].pop("description", None)
    return result


def build_request(*, instructions, context, message, config, tools):
    """仅裁剪发送给模型的历史轮次，不改动规范条件与已持久化的对话记录。"""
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
        # 按完整轮次从最早一轮起裁剪，不截断半句文本。
        end = 1
        if history[0].get("role") == "user":
            while end < len(history) and history[end].get("role") != "user":
                end += 1
        history = history[end:]
    removed = original_count - len(history)
    messages = [system, *history, user]
    return AssistantRequest(messages, compact_tools, size(messages), removed)
