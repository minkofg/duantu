"""Read-only review of implementation deliverables; write only the review report here."""
from pathlib import Path
from datetime import datetime, timezone
import hashlib
import json
import re
import struct
import urllib.parse
import xml.etree.ElementTree as ET

CANONICAL = Path(__file__).resolve().parents[3]
IMPLEMENTATION = Path(r"D:\ai\deepseek\毕业设计")
PACK = IMPLEMENTATION / "docs/实施/T6-准备阶段"
EVIDENCE = CANONICAL / "docs/实施/证据"
problems = []

def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def check(condition, message):
    if not condition:
        problems.append(message)

def leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    else:
        yield value

baseline = read_json(EVIDENCE / "T6-第33轮执行前基线.json")
hash_checks = {}
for group in ("production", "experiments", "old_rehearsal_evidence"):
    rows = baseline[group]
    mismatches = []
    for row in rows:
        path = (IMPLEMENTATION / row["path"]).resolve()
        check(path.is_relative_to(IMPLEMENTATION), f"Unexpected baseline path: {row['path']}")
        if not path.is_file() or sha(path).lower() != row["sha256"].lower():
            mismatches.append(row["path"])
    hash_checks[group] = {"files": len(rows), "mismatches": mismatches}
    check(not mismatches, f"Changed protected files in {group}: {mismatches}")
pending = baseline["pending_dataset"]
check(sha(IMPLEMENTATION / pending["path"]).lower() == pending["sha256"].lower(), "Original pending catalog changed")

template = read_json(PACK / "正式实验模板.json")
rules = template["design_rules_confirmed"]
check(all(v is None for v in leaves(template["results"])), "Formal results contain measured/pre-filled values")
check(rules["planned_logical_runs"] == 200, "Planned runs must be 200")
check(rules["main_control_runs"] == 160 and rules["diagnostic_runs"] == 40, "Incorrect stratum denominators")
expected_seeds = [20261025, 20261026, 20261027, 20261028, 20261029, 20261030, 20261031, 20261101, 20261102, 20261103]
check(rules["seeds"] == expected_seeds, "Seed list changed")
expected_params = dict(population=80, elites=2, tournament_size=3, crossover_rate=.8, mutation_rate=.2, max_generations=60, max_submissions=4000, wall_clock_limit_seconds=5.0)
check(rules["algorithm_params"] == expected_params, "GA default parameters changed")
tasks = template["frozen_fields_pending"]["tasks"]
check(len(tasks) == 10 and len({t["task_id"] for t in tasks}) == 10, "Ten distinct task templates required")
check(sum(t["fault_injected"] is True for t in tasks) == 2, "Exactly two fault diagnostic tasks required")
check(all(t["input_snapshot"] is None and t["frozen_at"] is None for t in tasks), "Actual task bindings unexpectedly populated")

catalog = read_json(PACK / "真实景点资料核实清单.json")
original = read_json(IMPLEMENTATION / pending["path"])
places = catalog["places"]
original_codes = {p["code"] for p in original["places"]}
codes = [p["code"] for p in places]
check(len(codes) == 20 and len(set(codes)) == 20 and set(codes) == original_codes, "Catalog IDs missing/replaced")
check(catalog["planning_ready"] is False, "Candidate packet improperly enabled")
for place in places:
    check(place["planning_allowed"] is False, f"Place enabled: {place['code']}")
    check(place["transport_ready"] is False, f"Traffic populated: {place['code']}")
    fields = place["fields"]
    check(fields.get("coordinates") is None, f"Coordinates populated: {place['code']}")
    if fields.get("ticket_status") == "unknown":
        check(fields.get("ticket_standard_adult_cents") is None, f"Unknown ticket replaced by value: {place['code']}")
    for evidence in place.get("evidence", []):
        check(bool(evidence.get("url")) and bool(evidence.get("checked_on")), f"Missing source/date: {place['code']}")
catalog_md = (PACK / "真实景点资料核实清单.md").read_text(encoding="utf-8-sig")
check(set(re.findall(r"CS-REAL-\d{2}", catalog_md)) == original_codes, "MD and JSON catalog IDs differ")

links = []
for doc in sorted(PACK.glob("*.md")):
    for target in re.findall(r"\]\(([^\n]+?)\)", doc.read_text(encoding="utf-8-sig")):
        target = target.strip().strip("<>")
        if target.startswith(("http:", "https:", "mailto:", "#")):
            continue
        raw = urllib.parse.unquote(target.split("#", 1)[0])
        resolved = (doc.parent / raw).resolve()
        exists = resolved.exists()
        links.append({"document": doc.name, "target": target, "exists": exists})
        check(exists, f"Missing local link: {doc.name} -> {target}")

figures = []
fig_dir = PACK / "图"
sources = sorted(fig_dir.glob("*.mmd"))
check(len(sources) == 5, "Five original Mermaid sources required")
for source in sources:
    svg, png = source.with_suffix(".svg"), source.with_suffix(".png")
    check(svg.is_file() and png.is_file(), f"Missing rendered figure: {source.stem}")
    if not svg.is_file() or not png.is_file():
        continue
    tree = ET.parse(svg).getroot()
    view_box = [float(x) for x in tree.attrib["viewBox"].replace(",", " ").split()]
    base_box = [float(x) for x in tree.attrib.get("data-t6-source-viewbox", "").split()]
    margin = float(tree.attrib.get("data-t6-padding-margin", "0"))
    check(len(base_box) == 4 and margin >= 36, f"Missing SVG padding metadata: {svg.name}")
    if len(base_box) == 4:
        expected_box = [base_box[0]-margin, base_box[1]-margin, base_box[2]+2*margin, base_box[3]+2*margin]
        check(all(abs(a-b) < .02 for a,b in zip(view_box, expected_box)), f"SVG canvas padding inconsistent: {svg.name}")
    raw = png.read_bytes()
    check(raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR", f"Invalid PNG: {png.name}")
    size = struct.unpack(">II", raw[16:24])
    check(min(size) > 100 and len(raw) > 5000, f"Empty/tiny PNG: {png.name}")
    figures.append({"name": source.stem, "viewBox": view_box, "png_size": size, "png_bytes": len(raw), "svg_sha256": sha(svg), "png_sha256": sha(png)})

report = {
    "checked_utc": datetime.now(timezone.utc).isoformat(),
    "scope": "Implementation read-only; no main DB, keys, network, model/maps calls, or experiment execution. Source/packet/link/image-container checks; factual and visual checks recorded separately.",
    "protected_hashes": hash_checks,
    "original_pending_catalog_unchanged": sha(IMPLEMENTATION / pending["path"]).lower() == pending["sha256"].lower(),
    "formal_template": {"planned_runs": 200, "task_count": len(tasks), "seed_count": len(rules["seeds"]), "result_leaf_count": len(list(leaves(template["results"]))), "result_leaves_all_null": all(v is None for v in leaves(template["results"]))},
    "catalog": {"places": len(places), "priority_detailed": sum(p.get("priority") == "detailed" for p in places), "ready": catalog["planning_ready"]},
    "local_links": links,
    "figures": figures,
    "problems": problems,
    "passed": not problems,
}
output = EVIDENCE / "T6-文档交付独立核验.json"
output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({"passed": report["passed"], "problems": problems, "protected_hashes": hash_checks, "catalog": report["catalog"], "local_links": len(links), "figures": len(figures)}, ensure_ascii=False))
raise SystemExit(0 if report["passed"] else 1)
