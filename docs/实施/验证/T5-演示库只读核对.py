"""演示库只读核对：确认本轮修正没有改动演示数据与 T4 预算账。

只以只读模式打开 SQLite（`mode=ro`），不写任何一行。
"""

import json
import os
import sqlite3
import sys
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

path = settings.DATABASES["default"]["NAME"]
con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
cur = con.cursor()


def count(table: str) -> int:
    return cur.execute(f"select count(*) from {table}").fetchone()[0]


snapshot = {
    "db": str(path),
    "counts": {
        "auth_user": count("auth_user"),
        "planning_trip": count("planning_trip"),
        "planning_conditionversion": count("planning_conditionversion"),
        "planning_planversion": count("planning_planversion"),
        "planning_preview": count("planning_preview"),
        "planning_searchrun": count("planning_searchrun"),
        "planning_aibatch": count("planning_aibatch"),
        "planning_aicall": count("planning_aicall"),
        "planning_generationrequest": count("planning_generationrequest"),
        "sharing_publicroute": count("sharing_publicroute"),
        "sharing_publicrouteversion": count("sharing_publicrouteversion"),
        "sharing_publicroutecomment": count("sharing_publicroutecomment"),
        "sharing_reviewlog": count("sharing_reviewlog"),
        "catalog_place": count("catalog_place"),
        "catalog_placeversion": count("catalog_placeversion"),
        "catalog_transportleg": count("catalog_transportleg"),
        "catalog_catalogdataset": count("catalog_catalogdataset"),
    },
    "budget": cur.execute(
        "select id, budget_micros, reserved_micros, spent_micros, price_version from planning_aibudget order by id"
    ).fetchall(),
    "ledger": cur.execute(
        "select count(*), coalesce(sum(settled_micros),0), coalesce(sum(reserved_micros),0) from planning_ailedger"
    ).fetchone(),
    "live_calls": cur.execute("select count(*) from planning_aicall where source='live'").fetchone()[0],
    "catalog_revision": cur.execute("select revision from catalog_catalogstate where id=1").fetchone()[0],
    "datasets": cur.execute(
        "select key, is_synthetic, planning_ready, source_date, checked_at from catalog_catalogdataset order by key"
    ).fetchall(),
    "place_verification": cur.execute(
        "select verification_status, is_synthetic, planning_allowed, count(*) "
        "from catalog_place group by verification_status, is_synthetic, planning_allowed order by 1,2,3"
    ).fetchall(),
    "place_coordinate_status": cur.execute(
        "select coordinate_status, count(*) from catalog_place group by coordinate_status order by 1"
    ).fetchall(),
    "version_rule_status": cur.execute(
        "select requires_reservation_status, rest_allowed_status, duration_source_kind, count(*) "
        "from catalog_placeversion group by 1,2,3 order by 1,2,3"
    ).fetchall(),
    "transport_legs": cur.execute("select count(*), max(version_no) from catalog_transportleg").fetchone(),
}
con.close()
text = json.dumps(snapshot, ensure_ascii=False, indent=2)
# 自己写 UTF-8（不用 shell 重定向，避免写出 UTF-16/BOM 的“JSON”）
out = ROOT / "docs/实施/证据/T5-本地地图资料-演示库只读核对.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(text, encoding="utf8")
print(text)
print(f"\n已写入 {out}")
