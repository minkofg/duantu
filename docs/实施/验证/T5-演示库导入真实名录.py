"""把真实景区**待核实**名录导入演示库（先备份）。

演示库保持合成闭环可用；真实名录以「待核实/不可规划」并存，不进入候选清单。
不新增任何 QA 账号或行程，也不改预算账。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["DEEPSEEK_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-KEY.json")
os.environ["AMAP_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-AMAP.json")
os.environ.pop("DEEPSEEK_PRICE_JSON", None)

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402

DB = Path(settings.DATABASES["default"]["NAME"])
BACKUP_DIR = ROOT / "backups"
BACKUP_DIR.mkdir(exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
backup = BACKUP_DIR / f"T5-part2-before-real-import-{stamp}.sqlite3"

source = sqlite3.connect(str(DB))
target = sqlite3.connect(str(backup))
with target:
    source.backup(target)
target.close()
source.close()

call_command(
    "import_real_catalog",
    path=str(ROOT / "data/real/CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1.json"),
    apply=True,
    verbosity=0,
)
print(json.dumps({"backup": str(backup), "backup_bytes": backup.stat().st_size}, ensure_ascii=False))
