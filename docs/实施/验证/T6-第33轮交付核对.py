"""T6 第 33 轮交付核对：文档/JSON 一致性、空结果与未知字段、本地链接、图与源哈希。

只读检查（不写业务文件；结果打印到 stdout 并由调用方存档）。
工作目录 = 项目根：python docs/实施/验证/T6-第33轮交付核对.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
T6 = ROOT / "docs/实施/T6-准备阶段"
VERIFY = ROOT / "docs/实施/验证"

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

NEW_OR_CHANGED_DOCS = [
    "docs/实施/T6-准备阶段/正式实验方案-v1.md",
    "docs/实施/T6-准备阶段/正式实验模板.json",
    "docs/实施/T6-准备阶段/真实景点资料核实清单.md",
    "docs/实施/T6-准备阶段/真实景点资料核实清单.json",
    "docs/实施/T6-准备阶段/README-复现与运行.md",
    "docs/实施/T6-准备阶段/答辩演示脚本.md",
    "docs/实施/T6-准备阶段/正式实验待办.md",
    "docs/实施/T6-准备阶段/资料与许可清单.md",
    "docs/实施/验证/T6-图渲染.py",
    "docs/实施/证据/T6-第33轮-图渲染.json",
    "docs/实施/T6-第33轮回执.md",
]

problems: list[str] = []
report: dict = {"checks": {}}


def fail(message: str) -> None:
    problems.append(message)


def check_place_list() -> None:
    data = json.loads((T6 / "真实景点资料核实清单.json").read_text(encoding="utf8"))
    places = data["places"]
    ids = [p["code"] for p in places]
    check = {
        "total_ids": len(ids),
        "unique_ids": len(set(ids)),
        "planning_ready_all_false": all(not p["planning_allowed"] for p in places),
        "transport_all_empty": all(p["transport_ready"] is False for p in places),
        "dataset_planning_ready": data["planning_ready"],
        "provider_route_data_included": data["provider_route_data_included"],
    }
    if len(ids) != 20 or len(set(ids)) != 20:
        fail(f"20 个 ID 不齐备或重复：{len(ids)} / {len(set(ids))}")
    if not check["planning_ready_all_false"]:
        fail("存在 planning_allowed=true 的条目")
    if check["dataset_planning_ready"] is not False:
        fail("清单 planning_ready 不是 false")
    if check["provider_route_data_included"] is not False:
        fail("provider_route_data_included 不是 false")

    # 未知字段必须保持 null/unknown，不能是 0 或空串
    unknown_ok = True
    for place in places:
        fields = place["fields"]
        if fields["ticket_status"] == "unknown" and fields["ticket_standard_adult_cents"] is not None:
            unknown_ok = False
            fail(f"{place['code']} 票价状态 unknown 但给了数值")
        for key in ("open_window", "last_entry_sod", "coordinates", "parking_entrance"):
            if fields.get(key) == 0 or fields.get(key) == "":
                unknown_ok = False
                fail(f"{place['code']}.{key} 用 0/空串冒称已知")
    check["unknown_fields_are_null"] = unknown_ok

    # 与 Markdown 表格一致：MD 里的 20 行 ID 与名称
    md = (T6 / "真实景点资料核实清单.md").read_text(encoding="utf8")
    md_rows = re.findall(r"^\|\s*(CS-REAL-\d\d)\s*\|\s*([^|]+?)\s*\|", md, re.MULTILINE)
    md_ids = [code for code, _ in md_rows]
    md_names = {code: name for code, name in md_rows}
    json_names = {p["code"]: p["source_name"] for p in places}

    def normalize(name: str) -> str:
        # MD 表格单元格里会附「（别名：…）」说明，比较时去掉
        return re.sub(r"（[^）]*）", "", name).strip()

    check["md_rows"] = len(md_ids)
    check["md_ids_match_json"] = set(md_ids) == set(json_names)
    mismatched = [
        code
        for code in json_names
        if code in md_names and normalize(md_names[code]) != json_names[code]
    ]
    check["name_mismatches"] = mismatched
    if not check["md_ids_match_json"]:
        fail("Markdown 与 JSON 的 20 个 ID 不一致")
    if mismatched:
        fail(f"名称不一致：{mismatched}")
    report["checks"]["place_list"] = check


def check_template_all_null() -> None:
    """`results` 区块里每个叶子都必须是 null（设计常量与字段说明放在别处）。"""

    data = json.loads((T6 / "正式实验模板.json").read_text(encoding="utf8"))
    results = data["results"]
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

    walk(results, "results")
    design = data["design_rules_confirmed"]
    check = {
        "status": data["status"],
        "non_null_leaf_count": len(non_null),
        "non_null_leaves": non_null[:10],
        "design_planned_logical_runs": design["planned_logical_runs"],
        "design_seeds_count": len(design["seeds"]),
        "design_algorithm_version": design["algorithm_version"],
        "formal_entry_status": design["formal_entry_status"],
        "has_run_record_schema": "run_record_schema" in data,
    }
    if non_null:
        fail(f"模板 results 不是全 null：{non_null[:5]}")
    if "NOT_REGISTERED" not in data["status"]:
        fail("模板状态未标明未注册/未冻结")
    if check["design_planned_logical_runs"] != 200:
        fail("模板里的计划规模不是 200")
    if check["design_seeds_count"] != 10:
        fail("模板里的种子不是 10 个")
    report["checks"]["template"] = check


def check_local_links() -> None:
    missing: list[str] = []
    checked = 0
    for relative in NEW_OR_CHANGED_DOCS:
        path = ROOT / relative
        if path.suffix != ".md" or not path.exists():
            continue
        text = path.read_text(encoding="utf8")
        for label, target in re.findall(r"\[([^\]]+)\]\(([^)]+)\)", text):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            clean = target.split("#", 1)[0]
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
    evidence = json.loads((ROOT / "docs/实施/证据/T6-第33轮-图渲染.json").read_text(encoding="utf8"))
    rows = []
    for mmd in sorted(fig.glob("*.mmd")):
        svg = mmd.with_suffix(".svg")
        png = mmd.with_suffix(".png")
        rows.append(
            {
                "source": mmd.name,
                "svg": svg.stat().st_size if svg.exists() else 0,
                "png": png.stat().st_size if png.exists() else 0,
            }
        )
    check = {
        "mmd_count": len(rows),
        "svg_count": sum(1 for row in rows if row["svg"]),
        "png_count": sum(1 for row in rows if row["png"]),
        "render_evidence_passed": evidence["passed"],
        "figures": rows,
    }
    if check["mmd_count"] != 5 or check["svg_count"] != 5 or check["png_count"] != 5:
        fail("源图/成品数量不是 5+5+5")
    if not evidence["passed"]:
        fail("图渲染证据不是 passed")
    report["checks"]["figures"] = check


def check_source_hashes() -> None:
    import hashlib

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


def main() -> int:
    check_place_list()
    check_template_all_null()
    check_local_links()
    check_figures()
    check_source_hashes()
    report["changed_docs"] = [
        {"path": relative, "bytes": (ROOT / relative).stat().st_size if (ROOT / relative).exists() else 0}
        for relative in NEW_OR_CHANGED_DOCS
    ]
    report["problems"] = problems
    report["passed"] = not problems
    out = ROOT / "docs/实施/证据/T6-第33轮-交付核对.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": report["passed"], "problems": problems}, ensure_ascii=False, indent=2))
    for name, payload in report["checks"].items():
        if name == "figures":
            print(f"figures: mmd={payload['mmd_count']} svg={payload['svg_count']} png={payload['png_count']}")
        elif name == "source_hashes":
            print(f"source_hashes: checked={payload['checked']} changed={len(payload['changed'])}")
        elif name == "local_links":
            print(f"local_links: checked={payload['checked']} missing={len(payload['missing'])}")
        else:
            print(f"{name}: ok")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
