"""跨进程重放确定性：同一输入同一 seed 的**完整 GA 输出**必须一致。

做法：在三个不同 `PYTHONHASHSEED` 的独立子进程里各跑一次**真实生产入口**
（临时库 + `import_synthetic_catalog` + 条件确认 + 草稿 + `run_genetic_search`），
比较路线/状态/计数/算法版本；同时比较快照指纹，确认「输入相同」这个前提成立。

不访问真实模型/地图；数据库是每个子进程自己的临时库。

用法：python docs/实施/验证/T5-跨进程完整GA核验.py
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
EVIDENCE = ROOT / "docs/实施/证据/T5-第23轮-跨进程完整GA核验.json"
PARAMS = {"seed": "197", "population": "24", "max_generations": "4", "max_submissions": "200"}
ORDER = "SYN-A,SYN-B,SYN-C"


def run_case() -> dict:
    """在独立进程里跑一次完整 GA，返回可比较的输出。"""

    sys.path.insert(0, str(ROOT))
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["DEEPSEEK_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-KEY.json")
    os.environ["AMAP_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-AMAP.json")
    os.environ.pop("DEEPSEEK_PRICE_JSON", None)

    import django
    from django.conf import settings

    handle = tempfile.NamedTemporaryFile(prefix="t5_det_", suffix=".sqlite3", delete=False)
    handle.close()
    db = Path(handle.name)
    db.unlink(missing_ok=True)
    settings.DATABASES["default"]["NAME"] = str(db)
    django.setup()

    from django.core.management import call_command
    from django.test import Client

    from planning import search_services
    from planning.models import GenerationRequest, Trip
    from planning.testutils import import_catalog, make_users, ready_trip, seed_candidates
    from routesearch import ALGORITHM_VERSION

    try:
        call_command("migrate", interactive=False, verbosity=0)
        import_catalog()
        alice, _bob = make_users()
        seed_candidates(alice)
        client = Client()
        client.force_login(alice)
        trip = ready_trip(client, alice, order=ORDER, rests=())
        trip.refresh_from_db()

        params, seed = search_services.parse_params(PARAMS)
        search_input, snapshot = search_services.compile_search_input(
            trip=trip, condition=trip.current_condition, mode=search_services.mode_for(trip)
        )
        response, _replayed = search_services.run_genetic_search(
            user=alice, trip=trip, expected_revision=trip.revision,
            params=params, seed=seed, request_key="det-case",
        )
        row = GenerationRequest.objects.get(trip=trip, request_key="det-case")
        run = trip.search_runs.order_by("-id").first()
        return {
            "python_hash_seed": os.environ.get("PYTHONHASHSEED", ""),
            "algorithm_version": ALGORITHM_VERSION,
            "snapshot_key": search_input.snapshot_key,
            "catalog_revision": snapshot.catalog_revision,
            "search_run_status": run.status,
            "stop_reason": run.stop_reason,
            "best_order": list(run.best_order or []),
            "counts": {key: int(value) for key, value in dict(run.counts or {}).items()},
            "request_status": row.status,
            "preview_present": run.preview_id is not None,
            "response_ok": bool(response.get("ok")),
            "search_runs": Trip.objects.get(pk=trip.pk).search_runs.count(),
        }
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(db) + suffix).unlink(missing_ok=True)
            except PermissionError:
                pass


def main() -> int:
    results = []
    for hash_seed in ("1", "2", "7"):
        env = {
            **os.environ,
            "PYTHONHASHSEED": hash_seed,
            "PYTHONDONTWRITEBYTECODE": "1",
            "DEEPSEEK_API_KEY": "",
            "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
            "AMAP_CONFIG_PATH": str(ROOT / "review-NO-REAL-AMAP.json"),
        }
        env.pop("DEEPSEEK_PRICE_JSON", None)
        raw = subprocess.check_output(
            [sys.executable, "-B", "-X", "utf8", str(Path(__file__)), "--case"],
            env=env, cwd=ROOT,
        ).decode("utf-8").strip()
        # 导入命令会往 stdout 写一行“导入完成…”，结果 JSON 是最后一行
        results.append(json.loads(raw.splitlines()[-1]))

    comparable = ["algorithm_version", "snapshot_key", "search_run_status", "stop_reason",
                  "best_order", "counts", "request_status", "preview_present", "response_ok"]
    canonical = [
        json.dumps({key: item[key] for key in comparable}, sort_keys=True, separators=(",", ":"))
        for item in results
    ]
    digests = [hashlib.sha256(text.encode()).hexdigest() for text in canonical]
    same_input = len({item["snapshot_key"] for item in results}) == 1
    passed = len(set(digests)) == 1 and same_input

    report = {
        "case": "完整 GA：同输入同 seed，三个不同 PYTHONHASHSEED 的独立子进程",
        "params": PARAMS,
        "order": ORDER,
        "compared_fields": comparable,
        "same_snapshot_key": same_input,
        "digests": digests,
        "results": results,
        "passed": passed,
        "database": "每个子进程各自的临时库（已清理）",
        "network": "无真实模型/地图调用",
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": passed, "same_snapshot_key": same_input, "digests": digests},
                     ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    if "--case" in sys.argv:
        print(json.dumps(run_case(), ensure_ascii=False))
        raise SystemExit(0)
    raise SystemExit(main())
