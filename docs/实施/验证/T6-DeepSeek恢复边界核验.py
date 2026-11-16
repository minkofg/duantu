"""恢复边界核验：复现 Codex 的组合边界（异批整行 + 无换行半行），证明「拒绝时旧证据字节不变」。

在**临时证据目录**里做，不碰真实批次；输出 JSON 便于复核。

用法：python docs/实施/验证/T6-恢复边界核验.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(r"D:\ai\deepseek\毕业设计")
sys.path.insert(0, str(ROOT))

from experiments import RehearsalBoundaryError  # noqa: E402
from experiments import runner as runner_module  # noqa: E402
from experiments.freeze import build_manifest  # noqa: E402

EVIDENCE = ROOT / "docs/实施/证据/T6-第31轮-恢复边界核验.json"


def snapshot(work: Path) -> dict[str, str]:
    return {
        path.name: path.read_bytes().hex() for path in sorted(work.iterdir()) if path.is_file()
    }


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="t6_contract_", dir=str(ROOT)))
    patches = [
        patch.object(runner_module, "EVIDENCE_DIR", work),
        patch.object(runner_module, "RUNS_PATH", work / "runs.jsonl"),
        patch.object(runner_module, "MANIFEST_PATH", work / "冻结清单.json"),
        patch.object(runner_module, "CSV_PATH", work / "runs.csv"),
        patch.object(runner_module, "SUMMARY_PATH", work / "汇总.json"),
        patch.object(runner_module, "REPORT_PATH", work / "报告.md"),
    ]
    for item in patches:
        item.start()

    results: list[dict] = []
    try:
        manifest = build_manifest()
        runs = runner_module.RUNS_PATH
        runs_path = Path(runs)

        # 1) 正常 limit 1
        first = runner_module.run_batch(limit=1, manifest=manifest, quiet=True)
        results.append({"step": "limit1", "executed": first["this_run"]["executed"]})

        # 2) 追加「合法结构但异批」的整行
        foreign = {
            "kind": "start",
            "record_schema": runner_module.RECORD_SCHEMA,
            "run_key": "T01-initial-baseline|random|20261026",
            "attempt": 1,
            "frozen_digest": "foreign-batch",
            "task_id": "T01-initial-baseline",
            "group": "random",
            "seed": 20261026,
        }
        with runs_path.open("ab") as handle:
            handle.write(json.dumps(foreign).encode("utf8") + b"\n")
        # 3) 追加无换行半行
        half = b'{"kind": "start", "record_schema": 2, "run_key": "T01-initial'
        with runs_path.open("ab") as handle:
            handle.write(half)

        before = snapshot(work)
        refused = False
        try:
            runner_module.run_batch(limit=1, manifest=manifest, quiet=True)
        except RehearsalBoundaryError as exc:
            refused = True
            results.append({"step": "refusal", "error": str(exc)[:160]})
        after = snapshot(work)

        results.append(
            {
                "step": "contract",
                "foreign_batch_refused": refused,
                "all_evidence_bytes_unchanged": before == after,
                "new_files": sorted(set(after) - set(before)),
                "changed_files": sorted(
                    name for name in set(before) & set(after) if before[name] != after[name]
                ),
            }
        )
        # 4) 只读 verify 也不得写盘
        before_verify = snapshot(work)
        from experiments.__main__ import main as cli_main

        code = cli_main(["verify"])
        after_verify = snapshot(work)
        results.append(
            {
                "step": "verify_readonly",
                "exit_code": code,
                "unchanged": before_verify == after_verify,
            }
        )
    finally:
        for item in patches:
            item.stop()
        shutil.rmtree(work, ignore_errors=True)

    contract = next(item for item in results if item["step"] == "contract")
    report = {
        "scope": "组合边界：异批整行 + 无换行半行（临时目录，未触碰真实批次）",
        "steps": results,
        "passed": bool(
            contract["foreign_batch_refused"]
            and contract["all_evidence_bytes_unchanged"]
            and not contract["new_files"]
            and not contract["changed_files"]
            and results[-1]["unchanged"]
        ),
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({k: report[k] for k in ("passed",)}, ensure_ascii=False))
    print(json.dumps(contract, ensure_ascii=False))
    print(json.dumps(results[-1], ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
