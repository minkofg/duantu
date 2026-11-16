"""T5 第25轮阶段检查：只跑地图代理相关项（不重跑无关全套 GA 与已通过业务）。

每个检查单独进程、单独日志、记录退出码；环境屏蔽真实模型/地图配置，不访问真实服务。
"""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
PY = ROOT / ".venv/Scripts/python.exe"
NODE = "node"
OUT = ROOT / "docs/实施/证据"
env = {
    **os.environ,
    "PYTHONDONTWRITEBYTECODE": "1",
    "DEEPSEEK_API_KEY": "",
    "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
    "AMAP_CONFIG_PATH": str(ROOT / "review-NO-REAL-AMAP.json"),
}
env.pop("DEEPSEEK_PRICE_JSON", None)

checks = [
    ("地图全部测试", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "maps"]),
    ("SDK协议测试", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput", "maps.tests.SDKProtocolTests"]),
    ("地图面板假SDK", [NODE, str(ROOT / "docs/实施/验证/T5-地图面板假SDK核验.mjs")]),
    ("真实HTTP流程核验", [str(PY), "-B", "-X", "utf8", str(ROOT / "docs/实施/验证/T5-HTTP流程核验.py")]),
    ("配置", [str(PY), "-B", "-X", "utf8", "manage.py", "check"]),
]

results = []
for name, command in checks:
    path = OUT / f"T5-第25轮-{name}.txt"
    with path.open("w", encoding="utf8") as log:
        log.write(json.dumps(command, ensure_ascii=False) + "\n")
        log.flush()
        done = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    item = {"name": name, "exit_code": done.returncode, "log": str(path)}
    results.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)

(OUT / "T5-第25轮阶段检查汇总.json").write_text(
    json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8"
)
raise SystemExit(any(x["exit_code"] for x in results))
