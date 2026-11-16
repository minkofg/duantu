"""仅输出接手会话生命周期和公开回复，不读取推理、工具参数或认证信息。"""

import json
import sys
from pathlib import Path

session = Path(
    "C:/Users/JG/.codex/sessions/2026/10/30/"
    "rollout-2026-10-30T15-53-57-01a18bcd-1a76-7183-8918-71887eb67618.jsonl"
)
lifecycle = []
public = []
context = {}
last_activity = {}
for line in session.read_text(encoding="utf-8").splitlines():
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        continue
    payload = event.get("payload", {})
    kind = event.get("type")
    last_activity = {"time": event.get("timestamp"), "type": kind, "payload_type": payload.get("type")}
    if kind == "turn_context":
        context = {key: payload.get(key) for key in ("model", "effort")}
    elif kind == "event_msg" and payload.get("type") in (
        "task_started", "task_complete", "turn_aborted"
    ):
        lifecycle.append({"time": event.get("timestamp"), "type": payload["type"]})
    elif (
        kind == "response_item"
        and payload.get("type") == "message"
        and payload.get("role") == "assistant"
        and payload.get("phase") in ("commentary", "final_answer")
    ):
        public.append({
            "time": event.get("timestamp"),
            "phase": payload.get("phase"),
            "text": "".join(
                block.get("text", "") for block in payload.get("content", [])
                if block.get("type") == "output_text"
            )[-2000:],
        })
after = sys.argv[1] if len(sys.argv) > 1 else ""
print(json.dumps({
    "context": context, "lifecycle": lifecycle[-1:], "last_activity": last_activity,
    "public": [item for item in public if item["time"] > after][-2:]
}, ensure_ascii=False, indent=2))
