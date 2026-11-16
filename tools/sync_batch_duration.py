"""把**已记录**的分阶段计时汇总同步到 `AiBatch.duration_ms`（只同步，不重新计时）。

背景：早期版本的澄清/独立建议路径只写了 `timing`，没有把 `timing.total_ms` 同步到 `duration_ms`，
页面上显示成 0。本工具把这类批次的 `duration_ms` 同步为其**原有** `timing.total_ms`：

- 不重新计时、不发任何模型调用、不联网；
- 不修改 `timing` 本身（原始分阶段计时保持原样）；
- 不触碰预算、账项、费用与任何其他字段；
- 默认只预览（dry-run），加 `--apply` 才写库，并打印前后值。

用法：
    # 预览（不写库）
    .venv\\Scripts\\python.exe tools\\sync_batch_duration.py --trip 21
    # 写入
    .venv\\Scripts\\python.exe tools\\sync_batch_duration.py --trip 21 --apply
    # 指定批次
    .venv\\Scripts\\python.exe tools\\sync_batch_duration.py --batch 6 --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from planning.models import AiBatch  # noqa: E402


def candidates(*, trip_id: int | None, batch_id: int | None):
    query = AiBatch.objects.all()
    if batch_id is not None:
        query = query.filter(pk=batch_id)
    if trip_id is not None:
        query = query.filter(trip_id=trip_id)
    return query.order_by("pk")


def main() -> int:
    parser = argparse.ArgumentParser(description="同步已记录的 timing.total_ms 到 duration_ms（不重新计时）")
    parser.add_argument("--trip", type=int, default=None, help="只处理该行程的批次")
    parser.add_argument("--batch", type=int, default=None, help="只处理该批次")
    parser.add_argument("--apply", action="store_true", help="真正写库；缺省只预览")
    args = parser.parse_args()

    if args.trip is None and args.batch is None:
        parser.error("请至少指定 --trip 或 --batch")

    changed = 0
    checked = 0
    for batch in candidates(trip_id=args.trip, batch_id=args.batch):
        checked += 1
        timing = dict(batch.timing or {})
        total = timing.get("total_ms")
        before = batch.duration_ms
        if not isinstance(total, int) or total <= 0:
            print(f"批次 #{batch.pk}：timing 里没有可用的 total_ms（{total!r}），跳过")
            continue
        if before == total:
            print(f"批次 #{batch.pk}：duration_ms 已与 total_ms 一致（{before} ms），无需同步")
            continue
        if before not in (0, None):
            print(f"批次 #{batch.pk}：duration_ms={before} 非 0 且与 total_ms={total} 不同，"
                  f"按「只同步未记录的」原则跳过，请人工确认")
            continue
        print(f"批次 #{batch.pk}（行程 {batch.trip_id}，{batch.kind}）：duration_ms {before} → {total}"
              f"（来自原有 timing.total_ms，不重新计时）")
        changed += 1
        if args.apply:
            AiBatch.objects.filter(pk=batch.pk).update(duration_ms=total)
            batch.refresh_from_db()
            print(f"    已写入：duration_ms={batch.duration_ms}，timing 未改动={dict(batch.timing) == timing}")

    print()
    print(f"检查 {checked} 个批次；{'已同步' if args.apply else '待同步'} {changed} 个"
          f"{'' if args.apply else '（预览模式，未写库；加 --apply 生效）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
