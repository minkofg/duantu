"""T5 第23轮阶段检查：串行独立脚本、原始日志及退出码留存。

与 T4/T5 前几轮同一套口径：每个检查单独进程、单独日志、记录退出码；
全部使用屏蔽真实配置的环境（不读真实 secrets、不做真实模型/地图调用）。
"""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
CANONICAL = Path(r"D:\ai\gpt-code\毕业设计")
PY = ROOT / ".venv/Scripts/python.exe"
NODE = "node"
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
    ("全量业务", [str(PY), "-B", "-X", "utf8", "manage.py", "test", "--noinput"]),
    ("T1回归", [str(PY), "-B", "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-t", "."]),
    ("T2独立10探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T2-独立探针.py")]),
    ("T2尾项9探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T2-尾项探针.py")]),
    ("T3核心8探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T3-独立核心核验.py")]),
    ("T3业务10探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T3-独立业务探针.py")]),
    ("T4适配器14探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T4-独立适配器探针.py")]),
    ("T4业务22探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T4-独立业务探针.py")]),
    ("T4预算2探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T4-独立预算探针.py")]),
    ("T4并发2探针", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T4-独立并发探针.py")]),
    ("T5独立业务6项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-独立业务探针.py")]),
    ("T5公开版本一致性2项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-公开版本一致性探针.py")]),
    ("T5请求终态4项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-请求终态探针.py")]),
    ("T5完整草稿转换1项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-完整草稿转换探针.py")]),
    ("T5资料接入边界5项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-资料接入边界探针.py")]),
    ("T5跨进程确定性1项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-跨进程确定性探针.py")]),
    ("T5请求终态并发1项", [str(PY), "-B", "-X", "utf8", str(VERIFY / "T5-请求终态并发探针.py")]),
    ("跨进程完整GA核验", [str(PY), "-B", "-X", "utf8", str(ROOT / "docs/实施/验证/T5-跨进程完整GA核验.py")]),
    ("35组模拟脚本", [str(PY), "-B", "-X", "utf8", "tools/check_ai_scripts.py"]),
    ("四小案例", [str(PY), "-B", "-X", "utf8", "tools/check_search_cases.py"]),
    ("地图面板假SDK", [NODE, str(ROOT / "docs/实施/验证/T5-地图面板假SDK核验.mjs")]),
    ("配置", [str(PY), "-B", "-X", "utf8", "manage.py", "check"]),
    ("无遗漏迁移", [str(PY), "-B", "-X", "utf8", "manage.py", "makemigrations", "--check", "--dry-run"]),
    ("干净迁移", [str(PY), "-B", "-X", "utf8", "tools/check_clean_migrate.py"]),
    ("T0样例", [str(PY), "-B", "-X", "utf8", "tools/check_synthetic_sample.py"]),
    ("依赖", [str(PY), "-B", "-X", "utf8", "-m", "pip", "check"]),
]

results = []
for name, command in checks:
    path = OUT / f"T5-第23轮-{name}.txt"
    with path.open("w", encoding="utf8") as log:
        log.write(json.dumps(command, ensure_ascii=False) + "\n")
        log.flush()
        done = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    item = {"name": name, "exit_code": done.returncode, "log": str(path)}
    results.append(item)
    print(json.dumps(item, ensure_ascii=False), flush=True)

(OUT / "T5-第23轮阶段检查汇总.json").write_text(
    json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8"
)
raise SystemExit(any(x["exit_code"] for x in results))
