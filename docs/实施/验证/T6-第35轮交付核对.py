"""T6 第 35 轮限定收尾核对：交付 SVG 边距与幂等、PNG 由最终 SVG 导出、协议澄清一致、边界未越。

只读检查（不写业务文件；结果写入 docs/实施/证据/T6-第35轮-交付核对.json）。
工作目录任意：python docs/实施/验证/T6-第35轮交付核对.py
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from pathlib import Path


def _project_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "manage.py").exists() and (candidate / "docs").is_dir():
            return candidate
    raise SystemExit(f"找不到项目根（从 {__file__} 向上未发现 manage.py）")


ROOT = _project_root()
FIG = ROOT / "docs/实施/T6-准备阶段/图"
RENDER_SCRIPT = ROOT / "docs/实施/验证/T6-图渲染.py"
PLAN = ROOT / "docs/实施/T6-准备阶段/正式实验方案-v1.md"
TEMPLATE = ROOT / "docs/实施/T6-准备阶段/正式实验模板.json"

#: 第 33/34 轮证据与旧演练证据：本轮不得改动（值 = 本轮开始时的 SHA-256）
FROZEN_EVIDENCE = {
    "docs/实施/证据/T6-准备阶段/逐条运行.jsonl": "8791EB022A3B0D11107EDA4CABB06FC3681196C29578B144FF556E68E8F03F6F",
    "docs/实施/T6-第33轮回执.md": None,
    "docs/实施/T6-第34轮回执.md": None,
    "docs/实施/证据/T6-第34轮-图渲染.json": None,
    "docs/实施/证据/T6-第34轮-交付核对.json": None,
}

#: 生产与 experiments 源码基线（本轮不得改动）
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

problems: list[str] = []
report: dict = {"checks": {}}


def fail(message: str) -> None:
    problems.append(message)


def check_svg_padding() -> None:
    """交付 SVG 必须带边距标记，且画布 = 原始 viewBox ± 边距（不能叠加）。"""

    evidence = json.loads((ROOT / "docs/实施/证据/T6-第35轮-图渲染.json").read_text(encoding="utf8"))
    by_svg = {row["delivered_svg"].split("/")[-1]: row for row in evidence["figures"]}
    rows = []
    for svg in sorted(FIG.glob("*.svg")):
        text = svg.read_text(encoding="utf8")
        tag = re.search(r"<svg[^>]*>", text)
        assert tag is not None
        head = tag.group(0)
        source = re.search(r'data-t6-source-viewbox="([^"]+)"', head)
        margin = re.search(r'data-t6-padding-margin="(\d+)"', head)
        viewbox = re.search(r'\sviewBox="([^"]+)"', head)
        row = {
            "svg": svg.name,
            "has_source_marker": source is not None,
            "has_margin_marker": margin is not None,
            "viewbox": viewbox.group(1) if viewbox else "",
            "source_viewbox": source.group(1) if source else "",
            "margin": int(margin.group(1)) if margin else None,
            "evidence_matches": svg.name in by_svg,
            "evidence_rewritten": by_svg.get(svg.name, {}).get("svg_rewritten"),
        }
        rows.append(row)
        if not (row["has_source_marker"] and row["has_margin_marker"]):
            fail(f"{svg.name} 缺少边距标记属性")
            continue
        sx, sy, sw, sh = (float(v) for v in row["source_viewbox"].split())
        vx, vy, vw, vh = (float(v) for v in row["viewbox"].split())
        expected = (sx - row["margin"], sy - row["margin"], sw + 2 * row["margin"], sh + 2 * row["margin"])
        if any(abs(a - b) > 0.01 for a, b in zip((vx, vy, vw, vh), expected)):
            fail(f"{svg.name} 画布不是「原始 viewBox ± 边距」：{row['viewbox']} vs {expected}")
    check = {
        "svg_count": len(rows),
        "all_marked": all(r["has_source_marker"] and r["has_margin_marker"] for r in rows),
        "all_evidence_rewritten_false": all(r["evidence_rewritten"] is False for r in rows),
        "rows": rows,
    }
    if len(rows) != 5:
        fail(f"交付 SVG 不是 5 个：{len(rows)}")
    if not check["all_evidence_rewritten_false"]:
        fail("证据显示 SVG 被重复改写（可能叠加边距）")
    report["checks"]["svg_padding"] = check


def check_png_from_final_svg() -> None:
    """PNG 尺寸必须等于最终 SVG 画布 × 2（说明 PNG 由最终 SVG 导出），且四边不贴边。"""

    evidence = json.loads((ROOT / "docs/实施/证据/T6-第35轮-图渲染.json").read_text(encoding="utf8"))
    rows = []
    for row in evidence["figures"]:
        svg = FIG / Path(row["delivered_svg"]).name
        png = FIG / Path(row["png"]).name
        raw = png.read_bytes()
        ok_sig = raw[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", raw[16:24]) if ok_sig else (0, 0)
        canvas_w, canvas_h = row["canvas_width"], row["canvas_height"]
        edge = row["edge_check"]["edge_distances_px"]
        item = {
            "svg": svg.name,
            "png": png.name,
            "canvas": [canvas_w, canvas_h],
            "png_size": [width, height],
            "matches_canvas_x_scale": abs(width - canvas_w * 2) <= 4 and abs(height - canvas_h * 2) <= 4,
            "min_edge_px": min(edge.values()),
            "cleanup": row["cleanup"],
        }
        rows.append(item)
        if not ok_sig:
            fail(f"{png.name} PNG 签名不合法")
        if not item["matches_canvas_x_scale"]:
            fail(f"{png.name} 尺寸与最终 SVG 画布不符：{item['png_size']} vs {canvas_w}x{canvas_h}×2")
        if item["min_edge_px"] < 20:
            fail(f"{png.name} 内容贴边：最小边距 {item['min_edge_px']} px")
        if not all(row["cleanup"].values()):
            fail(f"{svg.name} 临时目录未清理干净：{row['cleanup']}")
    report["checks"]["png_from_svg"] = {"count": len(rows), "rows": rows}
    if not evidence["passed"]:
        fail("渲染证据不是 passed")


def check_no_sweep_logic() -> None:
    """渲染脚本不得有「扫描/按前缀年龄清理旧目录」的逻辑，只能清本次 mkdtemp 的确切路径。"""

    text = RENDER_SCRIPT.read_text(encoding="utf8")
    code_lines = [
        line for line in text.splitlines() if not line.strip().startswith("#") and "note" not in line
    ]
    body = "\n".join(code_lines)
    bad = []
    if "sweep_stale_profiles" in body:
        bad.append("仍存在 sweep_stale_profiles")
    if re.search(r"glob\(\s*f?[\"']t6_chrome", body):
        bad.append("仍按前缀 glob 清理旧目录")
    if "min_age" in body:
        bad.append("仍按年龄清理旧目录")
    if "_safe_rmtree" not in body:
        bad.append("缺少受限于预期临时目录的清理函数")
    if "is_relative_to" not in body:
        bad.append("清理前未校验解析后的绝对路径位于预期临时目录")
    report["checks"]["no_sweep"] = {"problems": bad}
    if bad:
        fail(f"渲染脚本清理逻辑不合要求：{bad}")


def check_protocol_consistency() -> None:
    """§0.4.1 与 §1 必须一致：请求侧调用前冻结、服务返回侧调用后追加；共享语义准确。"""

    plan = PLAN.read_text(encoding="utf8")
    template = json.loads(TEMPLATE.read_text(encoding="utf8"))
    design = template["design_rules_confirmed"]
    step1 = design["two_step_freeze"]["step_1_before_model_request"]["items"]
    step2 = design["two_step_freeze"]["step_2_after_call_returns"]["items"]
    checks = {
        "plan_step1_has_prompt_and_request_model": (
            "提示模板版本" in plan and "请求里的模型标识" in plan
        ),
        "plan_step2_has_served_model_and_usage": (
            "服务实际返回的模型标识" in plan and "usage" in plan
        ),
        "plan_says_do_not_mix": "不得混写" in plan,
        "plan_share_semantics": ("只有 B 组" in plan and "不注入" in plan),
        "template_step1": step1,
        "template_step2": step2,
        "template_has_pairing_share_rule": "pairing_share_rule" in design,
        "template_model_reference_split": (
            "frozen_before_call" in template["frozen_fields_pending"]["model_reference"]
            and "appended_after_call" in template["frozen_fields_pending"]["model_reference"]
        ),
    }
    if not checks["plan_step1_has_prompt_and_request_model"]:
        fail("方案 §0.4.1 未写明「调用前冻结提示模板版本与请求模型标识」")
    if not checks["plan_step2_has_served_model_and_usage"]:
        fail("方案 §0.4.1 未写明「调用后追加服务返回模型标识与 usage」")
    if not checks["plan_says_do_not_mix"]:
        fail("方案未写明两侧不得混写")
    if not checks["plan_share_semantics"]:
        fail("方案共享语义不准确（应写明只有 B 组注入候选、A 组不注入）")
    if not any("提示模板版本" in item for item in step1) or not any("请求里的模型标识" in item for item in step1):
        fail("模板 step_1 缺少提示模板版本或请求模型标识")
    if not any("服务实际返回的模型标识" in item for item in step2) or not any("usage" in item for item in step2):
        fail("模板 step_2 缺少服务返回模型标识或 usage")
    if not checks["template_has_pairing_share_rule"]:
        fail("模板缺少配对共享规则")
    if not checks["template_model_reference_split"]:
        fail("模板 model_reference 未区分调用前/调用后")
    report["checks"]["protocol"] = checks


def check_frozen_boundaries() -> None:
    changed = []
    for relative, prefix in BASELINE_SOURCE_HASHES.items():
        digest = hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()[:16]
        if digest != prefix:
            changed.append(relative)
    evidence_files = sorted((ROOT / "docs/实施/证据/T6-准备阶段").rglob("*"))
    file_count = sum(1 for path in evidence_files if path.is_file())
    report["checks"]["boundaries"] = {
        "source_files_changed": changed,
        "old_evidence_file_count": file_count,
        "frozen_evidence": {},
    }
    if changed:
        fail(f"生产或 experiments 源码被改动：{changed}")
    if file_count != 22:
        fail(f"旧演练证据文件数不是 22：{file_count}")
    for relative, expected in FROZEN_EVIDENCE.items():
        path = ROOT / relative
        if not path.exists():
            fail(f"历史证据缺失：{relative}")
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        report["checks"]["boundaries"]["frozen_evidence"][relative] = digest[:16]
        if expected and digest.upper() != expected.upper():
            fail(f"{relative} 内容被改动")


def main() -> int:
    check_svg_padding()
    check_png_from_final_svg()
    check_no_sweep_logic()
    check_protocol_consistency()
    check_frozen_boundaries()
    report["problems"] = problems
    report["passed"] = not problems
    out = ROOT / "docs/实施/证据/T6-第35轮-交付核对.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": report["passed"], "problems": problems}, ensure_ascii=False, indent=2))
    for name, payload in report["checks"].items():
        if name == "svg_padding":
            print(f"svg_padding: count={payload['svg_count']} all_marked={payload['all_marked']}")
        elif name == "png_from_svg":
            print(
                "png_from_svg: count={} min_edge={}px".format(
                    payload["count"], min(r["min_edge_px"] for r in payload["rows"])
                )
            )
        elif name == "boundaries":
            print(
                f"boundaries: sources_changed={len(payload['source_files_changed'])} "
                f"old_evidence={payload['old_evidence_file_count']}"
            )
        else:
            print(f"{name}: ok")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
