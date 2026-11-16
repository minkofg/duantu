"""T6 第 34 轮交付核对：文档/JSON 一致性、空结果与未知字段、本地链接、图与源哈希。

只读检查（不写业务文件；结果打印到 stdout，并写入 docs/实施/证据/T6-第34轮-交付核对.json）。
工作目录 = 项目根：python docs/实施/验证/T6-第34轮交付核对.py
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path


def _project_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "manage.py").exists() and (candidate / "docs").is_dir():
            return candidate
    raise SystemExit(f"找不到项目根（从 {__file__} 向上未发现 manage.py）")


ROOT = _project_root()
T6 = ROOT / "docs/实施/T6-准备阶段"

# 本轮开始时（改动前）记录的源哈希前缀，用于核对「生产与 experiments 源码未被改动」
BASELINE_SOURCE_HASHES = {
    "routesearch/__init__.py": "c4fc2a086abd304f",
    "routesearch/engine.py": "68b9a5189a053343",
    "routesearch/evaluate.py": "bfe2270d82584c09",
    "routesearch/model.py": "b64030825d54dfa2",
    "routesearch/operators.py": "d05fa63a3323a644",
    "routesearch/random_source.py": "6d756fa03a3ec737",
    "routesearch/runner.py": "241206a898d76973",
    "routesearch/serialize.py": "2e2265a3d52194bd",
    "tripcalc/__init__.py": "d3f8a058eb409585",
    "tripcalc/calculator.py": "c34850044c49c90f",
    "tripcalc/codes.py": "deb35991b0020f09",
    "tripcalc/model.py": "0350c5ad0583f2da",
    "tripcalc/sample.py": "abfc903c589fddb7",
    "tripcalc/validate.py": "3055868b59128390",
    "experiments/__init__.py": "0eeb97e0249f57c8",
    "experiments/__main__.py": "4417db54c2a07fae",
    "experiments/fixtures.py": "93a87c6c5a779b64",
    "experiments/formal.py": "c6fcce82b27e1517",
    "experiments/freeze.py": "d74b1eaf2f5d0bac",
    "experiments/index.py": "a673a211f4557b33",
    "experiments/runner.py": "908f49dd1b766048",
    "experiments/tasks.py": "90e5a6177ba0394d",
    "experiments/tests.py": "09b0a8982acd4ea8",
}

DOCS = [
    "docs/实施/T6-准备阶段/正式实验方案-v1.md",
    "docs/实施/T6-准备阶段/正式实验模板.json",
    "docs/实施/T6-准备阶段/真实景点资料核实清单.md",
    "docs/实施/T6-准备阶段/真实景点资料核实清单.json",
    "docs/实施/T6-准备阶段/README-复现与运行.md",
    "docs/实施/T6-准备阶段/答辩演示脚本.md",
    "docs/实施/T6-准备阶段/正式实验待办.md",
    "docs/实施/T6-准备阶段/资料与许可清单.md",
    "docs/实施/验证/T6-图渲染.py",
    "docs/实施/验证/T6-第34轮交付核对.py",
    "docs/实施/证据/T6-第34轮-图渲染.json",
    "docs/实施/T6-第34轮回执.md",
]

STALE_PHRASES = ["约束不可满足", "正式通过 140"]

#: 允许**引用**这些过强表述的文件（回执要说明「改掉了什么」，不能连描述都禁掉）
STALE_SCAN_EXCLUDE = {"docs/实施/T6-第34轮回执.md"}

problems: list[str] = []
report: dict = {"checks": {}}


def fail(message: str) -> None:
    problems.append(message)


def check_place_list() -> None:
    data = json.loads((T6 / "真实景点资料核实清单.json").read_text(encoding="utf8"))
    places = data["places"]
    ids = [p["code"] for p in places]
    check: dict = {
        "total_ids": len(ids),
        "unique_ids": len(set(ids)),
        "package_planning_ready": data["planning_ready"],
        "all_planning_allowed_false": all(p["planning_allowed"] is False for p in places),
        "all_transport_ready_false": all(p["transport_ready"] is False for p in places),
        "provider_route_data_included": data["provider_route_data_included"],
    }
    if len(ids) != 20 or len(set(ids)) != 20:
        fail(f"20 个 ID 不齐备或重复：{len(ids)} / {len(set(ids))}")
    if data["planning_ready"] is not False:
        fail("整包 planning_ready 不是 false")
    if not check["all_planning_allowed_false"]:
        fail("存在 planning_allowed=true 的条目")

    # pending_items 与 pending_notes 必须一致（合并项计数口径）
    mismatched_pending = [
        p["code"] for p in places if p["pending_items"] != len(p["pending_notes"])
    ]
    check["pending_items_consistent"] = not mismatched_pending
    check["pending_items_total"] = sum(p["pending_items"] for p in places)
    if mismatched_pending:
        fail(f"pending_items 与 pending_notes 条数不一致：{mismatched_pending}")
    if check["pending_items_total"] != data["summary"]["pending_items_total"]:
        fail("汇总 pending_items_total 与逐条合计不一致")

    # 未知字段必须是 null/unknown，不能是 0 或空串
    for place in places:
        fields = place["fields"]
        if fields["ticket_status"] == "unknown" and fields["ticket_standard_adult_cents"] is not None:
            fail(f"{place['code']} 票价状态 unknown 但给了数值")
        for key in ("open_window", "last_entry_sod", "coordinates", "parking_entrance"):
            if fields.get(key) in (0, ""):
                fail(f"{place['code']}.{key} 用 0/空串冒称已知")

    # MD 与 JSON 的 ID / 名称 / 合并项计数必须一致
    md = (T6 / "真实景点资料核实清单.md").read_text(encoding="utf8")
    rows = re.findall(
        r"^\|\s*(CS-REAL-\d\d)\s*\|\s*([^|]+?)\s*\|.*\|\s*(\d+)\s*\|\s*否\s*\|", md, re.MULTILINE
    )
    md_ids = [code for code, _, _ in rows]
    json_names = {p["code"]: p["source_name"] for p in places}
    md_pending = {code: int(count) for code, _, count in rows}

    def normalize(name: str) -> str:
        return re.sub(r"（[^）]*）", "", name).strip()

    md_names = {code: normalize(name) for code, name, _ in rows}
    check["md_rows"] = len(md_ids)
    check["md_ids_match_json"] = set(md_ids) == set(json_names)
    check["name_mismatches"] = [
        code for code in json_names if code in md_names and md_names[code] != json_names[code]
    ]
    check["pending_count_mismatches"] = [
        p["code"] for p in places if md_pending.get(p["code"]) != p["pending_items"]
    ]
    if not check["md_ids_match_json"]:
        fail("Markdown 与 JSON 的 20 个 ID 不一致")
    if check["name_mismatches"]:
        fail(f"名称不一致：{check['name_mismatches']}")
    if check["pending_count_mismatches"]:
        fail(f"MD 与 JSON 的待核实事项计数不一致：{check['pending_count_mismatches']}")

    # 不得把 2024/2025/临时口径写成当前规则
    for place in places:
        for item in place["evidence"]:
            if item["freshness"] == "historical_only" and "历史" not in (
                item.get("summary", "") + item.get("field", "")
            ):
                fail(f"{place['code']} 的历史来源未标注历史：{item['url']}")
    report["checks"]["place_list"] = check


def check_template() -> None:
    data = json.loads((T6 / "正式实验模板.json").read_text(encoding="utf8"))
    non_null: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")
        elif node is not None:
            non_null.append(f"{path}={node!r}")

    walk(data["results"], "results")
    design = data["design_rules_confirmed"]
    order = design["quality_order"]
    check = {
        "results_non_null_leaves": len(non_null),
        "quality_order": [(row["key"], row["direction"]) for row in order],
        "has_two_step_freeze": "two_step_freeze" in design,
        "has_cost_ledger_split": "cost_ledger_split" in design,
        "planned_logical_runs": design["planned_logical_runs"],
        "main_control_runs": design["main_control_runs"],
        "diagnostic_runs": design["diagnostic_runs"],
        "has_t06_branch_rule": "t06_branch_rule" in design,
        "has_t08_conditions": "t08_conditions_preserved" in design,
        "budget_stop_rule_mentions_new_requests_only": "只停止新增模型请求" in design["ai_budget_stop_rule"],
        "no_solution_wording_present": "no_solution_wording" in design,
    }
    if non_null:
        fail(f"模板 results 不是全 null：{non_null[:5]}")
    expected = [("interest_score", "max"), ("planned_count", "max"), ("drive_seconds", "min")]
    if check["quality_order"] != expected:
        fail(f"quality_order 方向不对：{check['quality_order']}")
    if not check["has_two_step_freeze"]:
        fail("模板缺少两步冻结说明")
    if not check["has_cost_ledger_split"]:
        fail("模板缺少费用四分口径")
    if (design["planned_logical_runs"], design["main_control_runs"], design["diagnostic_runs"]) != (200, 160, 40):
        fail("模板分母不是 200/160/40")
    if not check["has_t06_branch_rule"] or not check["has_t08_conditions"]:
        fail("模板缺少 T06 分支或 T08 条件说明")
    if not check["budget_stop_rule_mentions_new_requests_only"]:
        fail("预算触顶规则没有写「只停止新增模型请求」")
    report["checks"]["template"] = check


def check_local_links() -> None:
    missing: list[str] = []
    checked = 0
    for relative in DOCS:
        path = ROOT / relative
        if path.suffix != ".md" or not path.exists():
            continue
        for _label, target in re.findall(r"\[([^\]]+)\]\(([^)]+)\)", path.read_text(encoding="utf8")):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            clean = target.strip("<>").split("#", 1)[0]
            if not clean:
                continue
            checked += 1
            if not (path.parent / clean).exists():
                missing.append(f"{relative} -> {clean}")
    report["checks"]["local_links"] = {"checked": checked, "missing": missing}
    if missing:
        fail(f"本地链接缺失：{missing}")


def check_figures() -> None:
    fig = T6 / "图"
    evidence = json.loads((ROOT / "docs/实施/证据/T6-第34轮-图渲染.json").read_text(encoding="utf8"))
    rows = []
    for mmd in sorted(fig.glob("*.mmd")):
        rows.append(
            {
                "source": mmd.name,
                "svg": mmd.with_suffix(".svg").stat().st_size,
                "png": mmd.with_suffix(".png").stat().st_size,
            }
        )
    edge = {
        row["source"].split("/")[-1]: (row.get("edge_check") or {}).get("edge_distances_px")
        for row in evidence["figures"]
    }
    min_margin = min(
        (min(values.values()) for values in edge.values() if values), default=None
    )
    check = {
        "mmd_count": len(rows),
        "svg_count": sum(1 for row in rows if row["svg"]),
        "png_count": sum(1 for row in rows if row["png"]),
        "render_passed": evidence["passed"],
        "all_replaced_this_round": all(row["replaced"] for row in evidence["figures"]),
        "min_edge_margin_px": min_margin,
        "figures": rows,
    }
    if check["mmd_count"] != 5 or check["svg_count"] != 5 or check["png_count"] != 5:
        fail("源图/成品数量不是 5+5+5")
    if not evidence["passed"] or not check["all_replaced_this_round"]:
        fail("图渲染证据不是全通过或未全部替换")
    if min_margin is None or min_margin < 20:
        fail(f"存在贴边风险：最小边距 {min_margin} px")
    report["checks"]["figures"] = check


def check_source_hashes() -> None:
    changed = []
    for relative, prefix in BASELINE_SOURCE_HASHES.items():
        digest = hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()[:16]
        if digest != prefix:
            changed.append(f"{relative}: {prefix} -> {digest}")
    report["checks"]["source_hashes"] = {
        "checked": len(BASELINE_SOURCE_HASHES),
        "changed": changed,
        "note": "生产（routesearch/tripcalc）与 experiments/*.py 源码必须与本轮开始时一致",
    }
    if changed:
        fail(f"生产或 experiments 源码被改动：{changed}")


def check_stale_wording() -> None:
    hits = []
    for relative in DOCS:
        path = ROOT / relative
        if path.suffix != ".md" or not path.exists() or relative in STALE_SCAN_EXCLUDE:
            continue
        text = path.read_text(encoding="utf8")
        for phrase in STALE_PHRASES:
            if phrase in text:
                hits.append(f"{relative}: {phrase}")
    report["checks"]["stale_wording"] = {
        "hits": hits,
        "excluded": sorted(STALE_SCAN_EXCLUDE),
        "note": "回执需要说明改掉了什么，故允许其引用这些表述；交付文档里不得再出现。",
    }
    if hits:
        fail(f"仍有过强表述：{hits}")


def check_section_numbers() -> None:
    duplicated = []
    for relative in DOCS:
        path = ROOT / relative
        if path.suffix != ".md" or not path.exists():
            continue
        numbers = re.findall(r"^##\s+([一二三四五六七八九十]+)、", path.read_text(encoding="utf8"), re.MULTILINE)
        seen = [n for n in numbers if numbers.count(n) > 1]
        if seen:
            duplicated.append(f"{relative}: {sorted(set(seen))}")
    report["checks"]["section_numbers"] = {"duplicated": duplicated}
    if duplicated:
        fail(f"章节编号重复：{duplicated}")


def main() -> int:
    check_place_list()
    check_template()
    check_local_links()
    check_figures()
    check_source_hashes()
    check_stale_wording()
    check_section_numbers()
    report["changed_docs"] = [
        {"path": relative, "bytes": (ROOT / relative).stat().st_size if (ROOT / relative).exists() else 0}
        for relative in DOCS
    ]
    report["problems"] = problems
    report["passed"] = not problems
    out = ROOT / "docs/实施/证据/T6-第34轮-交付核对.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": report["passed"], "problems": problems}, ensure_ascii=False, indent=2))
    for name, payload in report["checks"].items():
        if name == "figures":
            print(
                f"figures: mmd={payload['mmd_count']} svg={payload['svg_count']} "
                f"png={payload['png_count']} min_edge={payload['min_edge_margin_px']}px"
            )
        elif name == "source_hashes":
            print(f"source_hashes: checked={payload['checked']} changed={len(payload['changed'])}")
        elif name == "local_links":
            print(f"local_links: checked={payload['checked']} missing={len(payload['missing'])}")
        else:
            print(f"{name}: ok")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
