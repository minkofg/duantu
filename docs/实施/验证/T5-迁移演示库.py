"""迁移演示库前先备份（SQLite 备份 API），迁移后核对行数与预算账。

只操作演示库 `db.sqlite3`；备份文件写到 `backups/`。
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

TABLES = (
    "auth_user",
    "planning_trip",
    "planning_conditionversion",
    "planning_planversion",
    "planning_preview",
    "planning_searchrun",
    "planning_aibatch",
    "planning_aicall",
    "planning_generationrequest",
    "sharing_publicroute",
    "sharing_publicrouteversion",
    "sharing_publicroutecomment",
    "catalog_place",
    "catalog_placeversion",
    "catalog_transportleg",
)


def snapshot(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    cur = con.cursor()
    data = {"counts": {}, "budget": None, "ledger": None, "catalog_revision": None}
    for table in TABLES:
        try:
            data["counts"][table] = cur.execute(f"select count(*) from {table}").fetchone()[0]
        except sqlite3.OperationalError:
            data["counts"][table] = None
    try:
        data["budget"] = cur.execute(
            "select budget_micros, reserved_micros, spent_micros from planning_aibudget order by id"
        ).fetchall()
    except sqlite3.OperationalError:
        pass
    try:
        data["ledger"] = cur.execute(
            "select count(*), coalesce(sum(settled_micros),0) from planning_ailedger"
        ).fetchone()
    except sqlite3.OperationalError:
        pass
    try:
        data["catalog_revision"] = cur.execute(
            "select revision from catalog_catalogstate where id=1"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        pass
    con.close()
    return data


stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
backup = BACKUP_DIR / f"T5-part2-before-migrate-{stamp}.sqlite3"

source = sqlite3.connect(str(DB))
target = sqlite3.connect(str(backup))
with target:
    source.backup(target)
target.close()
source.close()

before = snapshot(backup)
call_command("migrate", interactive=False, verbosity=1)
after = snapshot(DB)

report = {
    "db": str(DB),
    "backup": str(backup),
    "backup_bytes": backup.stat().st_size,
    "before": before,
    "after": after,
    "preserved": {
        table: (before["counts"].get(table), after["counts"].get(table))
        for table in TABLES
        if table not in {"catalog_place", "catalog_placeversion", "catalog_transportleg"}
    },
}
print(json.dumps(report, ensure_ascii=False, indent=2))
