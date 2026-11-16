"""历史快照只读重放核对：把演示库**复制一份**再重放，原库零改动。

用途：如实给出每条历史运行的重放对比、原/当前算法版本与确定性口径，
说明 `ga-1.0.0` 的确定性限制；**不修改任何旧记录、不重算任何旧成绩**。

用法：python docs/实施/验证/T5-历史快照只读重放核对.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
EVIDENCE = ROOT / "docs/实施/证据/T5-第23轮-历史快照只读重放核对.json"


def main() -> int:
    sys.path.insert(0, str(ROOT))
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["DEEPSEEK_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-KEY.json")
    os.environ["AMAP_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-AMAP.json")
    os.environ.pop("DEEPSEEK_PRICE_JSON", None)

    import django
    from django.conf import settings

    original = Path(settings.DATABASES["default"]["NAME"])
    handle = tempfile.NamedTemporaryFile(prefix="t5_hist_", suffix=".sqlite3", delete=False)
    handle.close()
    copy = Path(handle.name)
    shutil.copy2(original, copy)
    settings.DATABASES["default"]["NAME"] = str(copy)
    django.setup()

    from planning import search_services
    from planning.models import SearchRun
    from routesearch import ALGORITHM_VERSION

    rows = []
    try:
        for run in SearchRun.objects.order_by("pk"):
            item = {
                "run_id": run.pk,
                "trip_id": run.trip_id,
                "status": run.status,
                "algorithm_version": run.algorithm_version,
                "best_order": list(run.best_order or []),
                "counts": {key: int(value) for key, value in dict(run.counts or {}).items()},
                "has_replay_basis": run.has_replay_basis,
            }
            try:
                replay = search_services.replay_search_run(run=run)
                item["replay"] = {
                    "status": replay["replay_status"],
                    "best_order": replay["replay_best_order"],
                    "counts": replay["replay_counts"],
                    "matches_route": replay["matches_route"],
                    "matches_status": replay["matches_status"],
                    "counts_match": replay["counts_match"],
                    "wall_clock_triggered": replay["wall_clock_triggered"],
                    "original_algorithm_version": replay["original_algorithm_version"],
                    "replay_algorithm_version": replay["replay_algorithm_version"],
                    "algorithm_version_matches": replay["algorithm_version_matches"],
                    "exact_reproduction_claimed": replay["exact_reproduction_claimed"],
                    "determinism_note": replay["determinism_note"],
                    "note": replay["note"],
                }
            except Exception as exc:  # noqa: BLE001 - 如实记录不能重放的原因
                item["replay_error"] = f"{type(exc).__name__}: {exc}"
            rows.append(item)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(copy) + suffix).unlink(missing_ok=True)
            except PermissionError:
                pass

    report = {
        "note": "只读重放：先复制演示库再重放，原库零改动；不改旧记录、不重算旧成绩。",
        "current_algorithm_version": ALGORITHM_VERSION,
        "demo_db": str(original),
        "runs": rows,
        "summary": {
            "runs": len(rows),
            "same_algorithm_version": sum(
                1 for row in rows if row.get("replay", {}).get("algorithm_version_matches")
            ),
            "legacy_algorithm_version": sum(
                1 for row in rows if not row.get("replay", {}).get("algorithm_version_matches", True)
            ),
            "route_matches": sum(1 for row in rows if row.get("replay", {}).get("matches_route")),
            "status_matches": sum(1 for row in rows if row.get("replay", {}).get("matches_status")),
            "exact_reproduction_claimed": sum(
                1 for row in rows if row.get("replay", {}).get("exact_reproduction_claimed")
            ),
        },
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    for row in rows:
        replay = row.get("replay") or {}
        print(
            f"run{row['run_id']}: version={row['algorithm_version'] or '—'} "
            f"status={row['status']}→{replay.get('status')} "
            f"route_match={replay.get('matches_route')} status_match={replay.get('matches_status')} "
            f"counts_match={replay.get('counts_match')} exact_claimed={replay.get('exact_reproduction_claimed')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
