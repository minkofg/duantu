"""Apply bounded QA fixes to the diagram export helper, not application code."""
from pathlib import Path
import ast
import hashlib
import json
import os
import tempfile

canonical = Path(__file__).resolve().parents[3]
implementation = Path(r"D:\ai\deepseek\毕业设计")
helper = implementation / "docs/实施/验证/T6-图渲染.py"
readme = implementation / "docs/实施/T6-准备阶段/README-复现与运行.md"
original_helper = helper.read_text(encoding="utf-8-sig")
original_readme = readme.read_text(encoding="utf-8-sig")
replacements = [
    ('if len(raw) < 24 or raw[:8] != PNG_SIGNATURE:', 'if len(raw) < 24 or raw[:8] != PNG_SIGNATURE or raw[12:16] != b"IHDR":'),
    ('return {"available": True, "empty": True, "reason": "整张图是白的"}', 'return {"available": True, "empty": True, "ok": False, "reason": "整张图是白的"}'),
    ('allowed = (temp_root, work, profile)', 'allowed = (temp_root,)'),
    ('    if not any(resolved.is_relative_to(root.resolve(strict=False)) for root in allowed_roots):', '    if any(resolved == root.resolve(strict=False) for root in allowed_roots):\n        return False\n    if not any(resolved.is_relative_to(root.resolve(strict=False)) for root in allowed_roots):'),
    ('if result["edge_check"].get("ok", True) or not result["edge_check"].get("available"):', 'if not result["edge_check"].get("available") or result["edge_check"].get("ok") is True:'),
    ('    return row\n\n\ndef main()', '    if best is None and not row["failure"]:\n        row["failure"] = "像素边界检查未通过（空白或贴边）；原 PNG 成品保留"\n    return row\n\n\ndef main()'),
    ('edge = row["edge_check"]["edge_distances_px"]', 'edge = row["edge_check"].get("edge_distances_px", "未安装 Pillow，未进行像素边界检查")'),
]
updated_helper = original_helper
for before, after in replacements:
    if updated_helper.count(before) != 1:
        raise SystemExit(f"Expected one exact anchor, found {updated_helper.count(before)}: {before[:90]}")
    updated_helper = updated_helper.replace(before, after, 1)
ast.parse(updated_helper)

updated_readme = original_readme
for before, after in [
    ('install @mermaid-js/mermaid-cli --prefix $MM', 'install @mermaid-js/mermaid-cli@12.0.0 --prefix $MM'),
    ('两个步骤都**完全离线**（本机渲染）', '依赖准备步骤 0 需要联网或已有本地缓存；完成后两个渲染步骤均**离线**（本机渲染）'),
]:
    if updated_readme.count(before) != 1:
        raise SystemExit(f"README anchor not unique: {before}")
    updated_readme = updated_readme.replace(before, after, 1)

archive = canonical / "docs/实施/验证/T6-图渲染-DeepSeek第35轮原版.py"
archive.write_text(original_helper, encoding="utf-8")
records = []
for path, before, after in [(helper, original_helper, updated_helper), (readme, original_readme, updated_readme)]:
    assert path.resolve().is_relative_to(implementation)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".codex-edit", delete=False) as file:
        file.write(after)
        temp = Path(file.name)
    os.replace(temp, path)
    records.append({"path": str(path.relative_to(implementation)), "before_normalized_text_sha256": hashlib.sha256(before.encode()).hexdigest(), "after_normalized_text_sha256": hashlib.sha256(after.encode()).hexdigest(), "after_file_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
report = {"scope": "Codex QA corrections to diagram helper/README only; application and experiments untouched", "changes": records, "syntax_parsed": True}
(canonical / "docs/实施/证据/T6-导出辅助收尾修正.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(report, ensure_ascii=False))
