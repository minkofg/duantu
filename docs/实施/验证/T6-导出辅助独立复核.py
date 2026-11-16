"""Actually export one archived SVG with system Python (without Pillow)."""
from pathlib import Path
import hashlib
import importlib.util
import json
import shutil
import sys

canonical = Path(__file__).resolve().parents[3]
implementation = Path(r"D:\ai\deepseek\毕业设计")
helper = implementation / "docs/实施/验证/T6-图渲染.py"
source = implementation / "docs/实施/T6-准备阶段/图/05-执行与剩余规划.svg"
work = canonical / "docs/实施/证据/T6-导出辅助独立复核"
figures = work / "图"
figures.mkdir(parents=True, exist_ok=True)
svg = figures / source.name
shutil.copy2(source, svg)
before = hashlib.sha256(svg.read_bytes()).hexdigest()
spec = importlib.util.spec_from_file_location("t6_diagram_export_review", helper)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.ROOT = work
module.FIG_DIR = figures
module.EVIDENCE = work / "无Pillow实际导出.json"
exit_code = module.main()
after = hashlib.sha256(svg.read_bytes()).hexdigest()
report = json.loads(module.EVIDENCE.read_text(encoding="utf-8"))
row = report["figures"][0]
review = {
    "scope": "One actual Chrome export to isolated canonical evidence directory; no application/model/maps/database execution",
    "python": sys.executable,
    "helper_sha256": hashlib.sha256(helper.read_bytes()).hexdigest(),
    "pillow_available": importlib.util.find_spec("PIL") is not None,
    "exit_code": exit_code,
    "svg_unchanged_on_repeat_padding": before == after,
    "png_ok": row["ok"],
    "browser_exit": row["browser_exit"],
    "edge_check": row["edge_check"],
    "cleanup": row["cleanup"],
    "passed": exit_code == 0 and before == after and row["ok"] and row["browser_exit"] == 0 and all(row["cleanup"].values()),
}
(work / "独立复核.json").write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(review, ensure_ascii=False))
raise SystemExit(0 if review["passed"] else 1)
