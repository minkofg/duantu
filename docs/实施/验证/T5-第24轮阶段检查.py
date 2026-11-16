"""T5 第24轮阶段检查（只跑与审计追加/终态相关的必要项，不重复全套无关阶段）。

每个检查单独进程、单独日志、记录退出码；环境屏蔽真实模型/地图配置。
"""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
CANONICAL = Path(r"D:\ai\gpt-code\毕业设计")
PY = ROOT / ".venv/Scripts/python.exe"
OUT = ROOT / "docs/实施/证据"
VERIFY = CANONICAL / "docs/实施/验证"
env = {
    **os.environ,
    "PYTHONDONTWRITEBYTECODE": "1",
    "DEEPSEEK_API_KEY": "",
    "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
    "AMAP_CONFIG_PATH": str(ROOT / "review-NO-REAL-AMAP.json"),
}
env.pop("DEEPSEEK_PRICE_JSON", None)

checks = [
    ("T5审计并发探针2项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-审计并发探针.py")]),
    ("T5请求终态并发1项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-请求终态并发探针.py")]),
    ("T5请求终态4项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-请求终态探针.py")]),
    ("T5跨进程确定性1项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-跨进程确定性探针.py")]),
    ("重放确定性9项", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "planning.test_replay_determinism"]),
    ("请求终态18项", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "planning.test_request_terminal"]),
    ("请求日志15项", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "planning.test_t5_request_log"]),
    ("分享42项", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "sharing"]),
    ("配置", [str(PY), "-B", "-X", "utf8", "manage.py", "check"]),
]

results = []
for name, command in checks:
    path = OUT / f"T5-第24轮-{name}.txt"
    with path.open("w", encoding="utf8") as log:
        log.write(json.dumps(command, ensure_ascii=False) + "\n")
        log.flush()
        done = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    item = {"name": name, "exit_code": done.returncode, "log": str(path)}
    results.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)

(OUT / "T5-第24轮阶段检查汇总.json").write_text(
    json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8"
)
raise SystemExit(any(x["exit_code"] for x in results))
