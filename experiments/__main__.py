"""实验命令行入口。

freeze/run/verify/index 与 formal-selfcheck 保留原合成演练；formal register/inspect 只操作批次文件，
formal run/resume 需要显式选择 real provider。正式请求使用现有适配和共享预算。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import REHEARSAL_LABEL, RehearsalBoundaryError
from . import fixtures as fixture_defs
from . import formal as formal_module
from . import index as index_module
from . import runner as runner_module
from . import tasks as task_defs


def _freeze() -> dict:
    """生成冻结清单：**先校验旧清单与旧逐条记录，通过后才允许写入**。"""

    from .freeze import batch_id, build_manifest, load_manifest, verify_manifest, write_manifest

    manifest = build_manifest()

    # 旧证据先校验（**纯只读**，不在拒绝路径恢复）；不通过就拒绝，旧文件字节不变
    if runner_module.MANIFEST_PATH.exists():
        stored = load_manifest(runner_module.MANIFEST_PATH)
        verify_manifest(stored, current=manifest)
    records, _tail = runner_module.read_records(runner_module.RUNS_PATH)
    if records:
        runner_module.verify_records(records, manifest)

    write_manifest(runner_module.MANIFEST_PATH, manifest)
    print(f"冻结清单已写入：{runner_module.MANIFEST_PATH}")
    print(f"  批次号：{batch_id(manifest)}")
    print(f"  内容摘要：{manifest['content_digest']}")
    print(f"  清单 schema：{manifest['schema']}")
    print(f"  算法版本：{manifest['algorithm_version']}（未改动）")
    print(f"  源码文件：{len(manifest['source_sha256'])} 个（routesearch/tripcalc）")
    print(f"  任务：{len(manifest['tasks'])} 个；种子：{len(manifest['seeds'])} 个")
    return manifest


def batch_id_of(manifest: dict) -> str:
    from .freeze import batch_id as _batch

    return _batch(manifest)


def _run(limit: int | None) -> dict:
    """跑/续跑：写入顺序与校验全部由 `run_batch` 统一负责。"""

    summary = runner_module.run_batch(limit=limit)
    print(json.dumps(summary["denominator"], ensure_ascii=False, indent=2))
    print(json.dumps(summary["this_run"], ensure_ascii=False))
    return summary


def _verify() -> None:
    """**纯只读**校验既有证据：不修复、不留存、不写任何文件。"""

    from .freeze import build_manifest as _build, load_manifest as _load, verify_manifest as _verify

    stored = _load(runner_module.MANIFEST_PATH)
    _verify(stored, current=_build())
    records, tail = runner_module.read_records(runner_module.RUNS_PATH)
    report = runner_module.verify_records(records, stored) if records else {"checked": 0}
    tail_note = (
        f"；检测到尾部半行 {len(tail['tail_bytes'])} 字节（只读检查，未恢复）"
        if tail.get("tail_present")
        else ""
    )
    print(
        "冻结清单校验通过：清单自身一致、内容摘要与源码哈希均未漂移；"
        f"逐条记录校验 {report['checked']} 行通过{tail_note}"
    )


def _index() -> dict:
    index = index_module.write_index(runner_module.EVIDENCE_DIR)
    print(
        json.dumps(
            {
                "scenarios": index["scenario_count"],
                "with_function_expectation": index["scenarios_with_function_expectation"],
                "with_module_expectation": index["scenarios_with_module_expectation"],
                "independent_expectations": index["independent_expectations"]["total"],
                "indexed_assertions": index["independent_expectations"]["calc_summary"]["indexed_assertions"],
                "calc_functions": index["independent_expectations"]["calc_summary"][
                    "functions_using_calculator"
                ],
                "a_codes": len(index["a_codes"]),
                "small_cases": len(index["small_cases"]),
                "scripts": len(index["scripts"]),
                "probes": len(index["probes"]),
            },
            ensure_ascii=False,
        )
    )
    return index


def _formal() -> None:
    """无子命令调用 formal 时给出明确缺失选项；不构造真实 provider。"""

    formal_module.formal_entry()


def _formal_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m experiments formal",
        description="真实资料正式实验的注册、只读检查、运行与续跑入口",
    )
    commands = parser.add_subparsers(dest="formal_action", required=True)

    register = commands.add_parser("register", help="固化 v9.1 真实任务和请求前完整快照；零模型调用")
    register.add_argument("--preparation-dir", required=True, help="v9.1 真实任务准备包目录")
    register.add_argument("--public-request-config", required=True, help="白名单公开请求设置及实际价表JSON；不得包含Key")
    register.add_argument("--model", required=True, help="经编排核对的非秘密请求模型标识")
    register.add_argument("--out-root", default=None, help="批次输出根目录；仅本地写入")
    register.add_argument("--temperature", type=float, default=0, help="冻结的生成温度，默认 0")
    register.add_argument("--max-tokens", type=int, default=1024, help="冻结的最大输出 token，默认 1024")

    inspect = commands.add_parser("inspect", help="直接比对冻结副本并只读查看批次；零 Key/预算读取")
    inspect.add_argument("--batch-dir", required=True, help="已注册批次目录")

    for action in ("run", "resume"):
        run = commands.add_parser(action, help="显式真实 provider 执行或续跑已注册批次")
        run.add_argument("--batch-dir", required=True, help="已注册批次目录")
        run.add_argument("--provider", choices=("real",), required=True, help="必须显式选择真实 provider")

    args = parser.parse_args(argv)
    if args.formal_action == "register":
        result = formal_module.register_real_batch(
            preparation_dir=Path(args.preparation_dir),
            out_root=Path(args.out_root) if args.out_root else None,
            request_model=args.model,
            public_request_config=Path(args.public_request_config),
            generation_params={"temperature": args.temperature, "max_tokens": args.max_tokens},
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.formal_action == "inspect":
        print(json.dumps(formal_module.inspect_formal_batch(Path(args.batch_dir)), ensure_ascii=False, indent=2))
        return 0

    result = formal_module.run_registered_batch(Path(args.batch_dir))
    summary = result["summary"]
    print(json.dumps(
        {
            "label": summary["label"],
            "batch_id": result["batch_id"],
            "batch_dir": result["batch_dir"],
            "this_run": summary["this_run"],
            "denominator": summary["denominator"],
            "by_status": summary["by_status"],
            "candidate_model_requests": summary["ai_evaluation"]["attempt_level_denominator"],
            "transport_sources": summary["source_counts"],
        },
        ensure_ascii=False,
        indent=2,
    ))
    print(f"报告：{result['report_path']}")
    return 0


def _formal_selfcheck(
    *,
    limit: int | None,
    out: str | None,
    interrupt_after: int | None,
    fail_runs: str | None,
    resume: str | None = None,
    provider_name: str = "scripted",
    provider_factory=None,
) -> dict:
    """离线流程自检（或续跑已有批次）：默认用**本地脚本替身**；`--provider real` 用真实适配。

    `--provider real` 本身就是明确选择：会使用**既有共享 AI 预算**（约 10 元既有额度，不需要另批），
    配置不全时在发送前阻断（0 次调用）。`provider_factory` 供测试注入替身工厂。
    """

    provider = None
    if provider_name == "real" and resume is None:
        factory = provider_factory or formal_module.real_provider_from_config
        provider = factory()
        print(
            "[提示] 使用真实适配（--provider real）：会使用既有共享 AI 预算；"
            "配置不全时在发送前阻断（0 次调用）。",
            file=sys.stderr,
        )

    result = formal_module.self_check(
        out_root=Path(out) if out else None,
        limit=limit,
        interrupt_after=interrupt_after,
        fail_runs=tuple(item for item in (fail_runs or "").split(",") if item),
        resume=Path(resume) if resume else None,
        provider=provider,
    )
    summary = result["summary"]
    print(json.dumps(
        {
            "label": formal_module.SELF_CHECK_LABEL,
            "batch_id": result["batch_id"],
            "batch_dir": result["batch_dir"],
            "this_run": summary["this_run"],
            "denominator": summary["denominator"],
            "by_status": summary["by_status"],
            "pairing": {
                key: summary["pairing"][key]
                for key in (
                    formal_module.PAIRING_BOTH,
                    formal_module.PAIRING_ONE,
                    formal_module.PAIRING_BOTH_FAILED,
                    formal_module.PAIRING_PENDING,
                )
            },
            "quality_compared_pairs": summary["quality_on_both_succeeded"]["compared_pairs"],
        },
        ensure_ascii=False,
        indent=2,
    ))
    print(f"报告：{result['batch_dir']}\\{formal_module.REPORT_NAME}")
    return result


def _realdata_dryrun(
    *, resources: str | None, out: str | None, applicable_date: str | None = None
) -> dict:
    """真实资料准备 dry-run：实际读资料版本、实际查本地 OSRM、编译快照；**不写数据库**。"""

    from . import realdata

    resources_path = Path(resources) if resources else (
        Path("docs/实施/T6-准备阶段/真实景点资料-20261030.json")
    )
    on_date = applicable_date or realdata.DEFAULT_APPLICABLE_DATE
    out_dir = Path(out) if out else (
        Path("docs/实施/证据/T6-真实资料准备") / f"dryrun-{on_date}"
    )
    result = realdata.dry_run(
        resources_path=resources_path, out_dir=out_dir, applicable_date=on_date
    )
    report_path = out_dir / "dry-run报告.md"
    report_path.write_text(realdata.render_report(result), encoding="utf8")
    bridge = realdata.catalog_records(result["snapshot"])
    search_input = realdata.search_input_from_snapshot(result["snapshot"])
    (out_dir / "导入预览-catalog记录.json").write_text(
        json.dumps(bridge, ensure_ascii=False, indent=2), encoding="utf8"
    )
    (out_dir / "导入预览-统一核算输入.json").write_text(
        json.dumps(search_input, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(
        json.dumps(
            {
                "version": result["version"],
                "dataset_key": result["snapshot"]["dataset"]["key"],
                "applicable_date": on_date,
                "nodes_total": result["nodes_total"],
                "nodes_with_position": result["nodes_with_position"],
                "nodes_missing_position": result["nodes_missing_position"],
                "pairs": result["pairs"],
                "expected_pairs": result["expected_pairs"],
                "unknown_pairs": result["unknown_pairs"],
                "anchor_failures": result["anchor_failures"],
                "missing": result["snapshot"]["missing_positions"],
                "position_comparisons": result["position_comparisons"],
                "bridge_candidates": len(search_input["candidate_ids"]),
                "bridge_excluded": search_input["excluded"],
                "bridge_legs": len(search_input["legs"]),
                "files": result["files"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"报告：{report_path}")
    return result


def _plan() -> None:
    """打印本次演练的计划规模（不跑）。"""

    planned = runner_module.planned_run_keys()
    print(
        json.dumps(
            {
                "label": REHEARSAL_LABEL,
                "tasks": len(task_defs.TASKS),
                "seeds": len(task_defs.SEEDS),
                "groups": list(task_defs.GROUP_LABELS.values()),
                "planned_runs": len(planned),
                "fixture_routes": {
                    task_id: [list(route) for route in fixture_defs.routes_for(task_id)]
                    for task_id in sorted({spec.task_id for spec in task_defs.TASKS})
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "formal":
        if len(argv) == 1:
            try:
                formal_module.formal_entry()
            except RehearsalBoundaryError as exc:
                print(f"[边界拒绝] {exc}", file=sys.stderr)
                return 2
        try:
            return _formal_cli(argv[1:])
        except RehearsalBoundaryError as exc:
            print(f"[边界拒绝] {exc}", file=sys.stderr)
            return 2

    parser = argparse.ArgumentParser(prog="python -m experiments", description=REHEARSAL_LABEL)
    parser.add_argument(
        "command",
        choices=(
            "freeze",
            "plan",
            "run",
            "verify",
            "index",
            "formal",
            "formal-selfcheck",
            "realdata-dryrun",
            "all",
        ),
        help=(
            "freeze=生成冻结清单；plan=打印计划；run=跑/续跑演练；verify=校验冻结；index=生成证据索引；"
            "formal register/inspect/run/resume=真实资料正式批次入口（请求只在显式 run/resume）；"
            "formal-selfcheck=正式流程的离线自检（合成资料+本地替身）；"
            "realdata-dryrun=真实资料版本检查/预览（读文件+查本地 OSRM+编译快照，不写数据库）；"
            "all=freeze+run+index"
        ),
    )
    parser.add_argument("--limit", type=int, default=None, help="本次最多执行多少次（用于小批验证）")
    parser.add_argument("--out", type=str, default=None, help="formal-selfcheck 的输出根目录")
    parser.add_argument(
        "--interrupt-after", type=int, default=None, help="formal-selfcheck 模拟中断：超过该尝试数就停"
    )
    parser.add_argument(
        "--fail-runs", type=str, default=None, help="formal-selfcheck 模拟异常的逻辑 run（逗号分隔）"
    )
    parser.add_argument(
        "--resume",
        type=str,
        default=None,
        help="formal-selfcheck 续跑：指定已有批次目录（复用已持久化候选，只重试异常/中断）",
    )
    parser.add_argument(
        "--provider",
        choices=("scripted", "real"),
        default="scripted",
        help="formal-selfcheck 的候选来源：scripted=本地脚本替身（默认）；real=真实模型适配（使用既有共享 AI 预算）",
    )
    parser.add_argument(
        "--resources",
        default=None,
        help="realdata-dryrun 的资料版本 JSON（默认 docs/实施/T6-准备阶段/真实景点资料-20261030.json）",
    )
    parser.add_argument(
        "--applicable-date",
        default=None,
        help="realdata-dryrun 的研究/行程适用日期（YYYY-MM-DD）；季节时窗按它解析",
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "freeze":
            _freeze()
        elif args.command == "plan":
            _plan()
        elif args.command == "run":
            _run(args.limit)
        elif args.command == "verify":
            _verify()
        elif args.command == "index":
            _index()
        elif args.command == "formal-selfcheck":
            _formal_selfcheck(
                limit=args.limit,
                out=args.out,
                interrupt_after=args.interrupt_after,
                fail_runs=args.fail_runs,
                resume=args.resume,
                provider_name=args.provider,
            )
        elif args.command == "realdata-dryrun":
            _realdata_dryrun(
                resources=args.resources,
                out=args.out,
                applicable_date=args.applicable_date,
            )
        elif args.command == "all":
            _freeze()
            _run(args.limit)
            _index()
    except RehearsalBoundaryError as exc:
        print(f"[边界拒绝] {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
