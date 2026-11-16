"""把 `docs/实施/T6-准备阶段/图/*.svg` 补齐画布边距，并由**最终 SVG** 导出 PNG。

交付关系（三者都在 `图/` 下）：

| 文件 | 角色 |
| --- | --- |
| `<name>.mmd` | **源图**（Mermaid 源；业务语义与内容，本轮不改） |
| `<name>.svg` | **带边距的交付 SVG**：本脚本就地为它补齐画布边距，**直接打开/导入也完整不裁切** |
| `<name>.png` | 由**最终 SVG** 导出的位图（本机 Chrome，2 倍设备像素比） |

要点：

1. **幂等**：SVG 根标签写入 `data-t6-source-viewbox`（mermaid 原始 viewBox）与 `data-t6-padding-margin`；
   每次运行都**先按原始 viewBox 归一化、再加边距**，因此反复生成**不会无限叠加边距**。
   若 mermaid 重新生成了 SVG（没有标记），则视为首次，加一次边距。
2. **PNG 从最终 SVG 导出**：不再在 HTML 包装里额外扩画布；PNG 校验（浏览器退出码 + PNG 签名 +
   IHDR 尺寸）通过后才**原子替换**成品，失败**保留原成品**并如实记原因。
3. **像素级边界检查**：量非白内容外接框到画布四边的距离；贴边则加大边距重渲（最多 3 次）。
4. **临时目录清理**：只删本次 `mkdtemp` 返回的**确切路径**，并先校验解析后的绝对路径位于预期临时目录内；
   **不扫描、不按前缀/年龄清理任何旧目录**。
5. `ROOT` 由脚本位置向上找 `manage.py` 推导；不装依赖、不联网、不改业务代码。

用法（工作目录任意）：
    python docs/实施/验证/T6-图渲染.py

写入：`图/<name>.svg`（补边距）、`图/<name>.png`（校验通过时替换）、
`docs/实施/证据/T6-第35轮-图渲染.json`。
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


def _project_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "manage.py").exists() and (candidate / "docs").is_dir():
            return candidate
    raise SystemExit(f"找不到项目根（从 {__file__} 向上未发现 manage.py）")


ROOT = _project_root()
FIG_DIR = ROOT / "docs/实施/T6-准备阶段/图"
EVIDENCE = ROOT / "docs/实施/证据/T6-第35轮-图渲染.json"
CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
SCALE = 2
MARGIN = 36  # 画布四周基础边距（px）
MAX_MARGIN_ATTEMPTS = 3  # 贴边时 36 → 72 → 144 逐次加大
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SOURCE_VIEWBOX_ATTR = "data-t6-source-viewbox"
PADDING_ATTR = "data-t6-padding-margin"

VIEWBOX_RE = re.compile(r'\sviewBox="([-\d.]+)[ ,]+([-\d.]+)[ ,]+([\d.]+)[ ,]+([\d.]+)"')
SVG_TAG_RE = re.compile(r"<svg[^>]*>")


def _viewbox(tag: str) -> tuple[float, float, float, float]:
    match = VIEWBOX_RE.search(tag)
    if match is None:
        raise ValueError("SVG 缺少 viewBox")
    return tuple(float(match.group(i)) for i in range(1, 5))  # type: ignore[return-value]


def pad_svg(svg_path: Path, margin: int) -> dict:
    """就地给 SVG 补画布边距（幂等）。返回前后 viewBox 与是否改写。"""

    text = svg_path.read_text(encoding="utf8")
    tag_match = SVG_TAG_RE.search(text)
    if tag_match is None:
        raise ValueError("找不到 <svg> 根标签")
    tag = tag_match.group(0)

    # 幂等关键：始终从**原始** viewBox 出发（有标记就用标记里的，没有就用当前值）
    source_match = re.search(rf'\s{SOURCE_VIEWBOX_ATTR}="([^"]+)"', tag)
    if source_match is not None:
        x, y, w, h = (float(v) for v in source_match.group(1).split())
        source_viewbox = f"{x:g} {y:g} {w:g} {h:g}"
    else:
        x, y, w, h = _viewbox(tag)
        source_viewbox = f"{x:g} {y:g} {w:g} {h:g}"

    new_viewbox = f"{x - margin:g} {y - margin:g} {w + 2 * margin:g} {h + 2 * margin:g}"
    new_tag = tag
    for pattern, replacement in (
        (r'\sviewBox="[^"]*"', f' viewBox="{new_viewbox}"'),
        (r'\swidth="[^"]*"', f' width="{w + 2 * margin:g}"'),
        (r'\sheight="[^"]*"', f' height="{h + 2 * margin:g}"'),
        (r'\sstyle="max-width:[^";]*(;[^"]*)?"', f' style="max-width: {w + 2 * margin:g}px;"'),
    ):
        if re.search(pattern, new_tag):
            new_tag = re.sub(pattern, replacement, new_tag, count=1)
    # 标记属性（先删旧的再写，保证只有一个）
    new_tag = re.sub(rf'\s{SOURCE_VIEWBOX_ATTR}="[^"]*"', "", new_tag)
    new_tag = re.sub(rf'\s{PADDING_ATTR}="[^"]*"', "", new_tag)
    new_tag = new_tag.replace(
        ">", f' {SOURCE_VIEWBOX_ATTR}="{source_viewbox}" {PADDING_ATTR}="{margin}">', 1
    )

    changed = new_tag != tag
    if changed:
        svg_path.write_text(text.replace(tag, new_tag, 1), encoding="utf8")
    return {
        "svg": str(svg_path.relative_to(ROOT)).replace("\\", "/"),
        "source_viewbox": source_viewbox,
        "padded_viewbox": new_viewbox,
        "margin": margin,
        "canvas_width": int(w + 2 * margin),
        "canvas_height": int(h + 2 * margin),
        "svg_rewritten": changed,
    }


def png_ok(path: Path) -> tuple[bool, int, int, str]:
    if not path.exists():
        return False, 0, 0, "临时 PNG 未生成"
    raw = path.read_bytes()
    if len(raw) < 24 or raw[:8] != PNG_SIGNATURE or raw[12:16] != b"IHDR":
        return False, 0, 0, "PNG 签名不合法"
    width, height = struct.unpack(">II", raw[16:24])
    if width < 100 or height < 100:
        return False, width, height, f"PNG 尺寸异常 {width}x{height}"
    return True, width, height, ""


def edge_check(path: Path, *, threshold: int = 6) -> dict:
    """像素级边界检查：非白内容外接框到画布四边的距离（依赖 Pillow，缺则如实标未检查）。"""

    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return {"available": False, "reason": "未安装 Pillow，跳过像素边界检查"}

    with Image.open(path) as image:
        rgb = image.convert("RGB")
        width, height = rgb.size
        pixels = rgb.load()
        min_x, min_y, max_x, max_y = width, height, -1, -1
        for y in range(height):
            for x in range(width):
                r, g, b = pixels[x, y]
                if r < 250 or g < 250 or b < 250:
                    min_x = min(min_x, x)
                    max_x = max(max_x, x)
                    min_y = min(min_y, y)
                    max_y = max(max_y, y)
    if max_x < 0:
        return {"available": True, "empty": True, "ok": False, "reason": "整张图是白的"}
    distances = {
        "left": min_x,
        "top": min_y,
        "right": width - 1 - max_x,
        "bottom": height - 1 - max_y,
    }
    touching = sorted(name for name, value in distances.items() if value <= threshold)
    return {
        "available": True,
        "empty": False,
        "image_width": width,
        "image_height": height,
        "content_bbox": [min_x, min_y, max_x, max_y],
        "edge_distances_px": distances,
        "threshold_px": threshold,
        "touching_edges": touching,
        "ok": not touching,
    }


def _safe_rmtree(path: Path, allowed_roots: tuple[Path, ...]) -> bool:
    """只删**预期临时目录内**的确切路径；路径不在允许范围内就不删。"""

    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    if any(resolved == root.resolve(strict=False) for root in allowed_roots):
        return False
    if not any(resolved.is_relative_to(root.resolve(strict=False)) for root in allowed_roots):
        return False
    if resolved == Path(resolved.anchor):
        return False
    shutil.rmtree(resolved, ignore_errors=True)
    return not resolved.exists()


def render_png(svg_path: Path, final_png: Path, canvas_w: int, canvas_h: int) -> dict:
    """由**最终 SVG**导出 PNG：唯一临时输出 → 校验 → 原子替换（失败保留原成品）。"""

    expected_w, expected_h = canvas_w * SCALE, canvas_h * SCALE
    result: dict = {
        "expected_png_width": expected_w,
        "expected_png_height": expected_h,
        "rendered": False,
        "failure": "",
        "edge_check": {},
    }
    temp_root = Path(tempfile.gettempdir())
    work = Path(tempfile.mkdtemp(prefix="t6_render_"))
    profile = Path(tempfile.mkdtemp(prefix="t6_chrome_"))
    allowed = (temp_root,)
    try:
        wrapper = work / f"{svg_path.stem}.html"
        wrapper.write_text(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>html,body{margin:0;padding:0;background:#fff}</style></head>"
            f"<body>{svg_path.read_text(encoding='utf8')}</body></html>",
            encoding="utf8",
        )
        # 临时文件名必须以 .png 结尾：Chrome 按扩展名判定截图格式
        temp_png = final_png.with_name(f"{final_png.stem}.tmp-{uuid.uuid4().hex[:8]}.png")
        command = [
            str(CHROME),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-crash-reporter",
            "--disable-breakpad",
            "--no-sandbox",
            f"--force-device-scale-factor={SCALE}",
            f"--user-data-dir={profile}",
            f"--window-size={canvas_w},{canvas_h}",
            "--virtual-time-budget=4000",
            f"--screenshot={temp_png}",
            wrapper.as_uri(),
        ]
        done = subprocess.run(command, capture_output=True, text=True, timeout=180)
        result["browser_exit"] = done.returncode
        result["browser_stderr_tail"] = (done.stderr or "")[-200:]
        if done.returncode != 0:
            result["failure"] = f"浏览器退出码 {done.returncode}"
        else:
            signature_ok, width, height, reason = png_ok(temp_png)
            result["temp_png_width"] = width
            result["temp_png_height"] = height
            if not signature_ok:
                result["failure"] = reason
            elif abs(width - expected_w) > 4 or abs(height - expected_h) > 4:
                result["failure"] = f"尺寸不符：{width}x{height} != 预期 {expected_w}x{expected_h}"
            else:
                result["png_bytes"] = temp_png.stat().st_size
                result["edge_check"] = edge_check(temp_png)
                result["rendered"] = True
                if not result["edge_check"].get("available") or result["edge_check"].get("ok") is True:
                    temp_png.replace(final_png)
                    result["replaced"] = True
        if not result.get("replaced") and temp_png.exists():
            temp_png.unlink()
    except Exception as exc:  # noqa: BLE001
        result["failure"] = f"{type(exc).__name__}: {exc}"
    finally:
        # 只清理本次 mkdtemp 返回的确切路径（且必须在预期临时目录内）
        result["cleanup"] = {
            "work": _safe_rmtree(work, allowed),
            "profile": _safe_rmtree(profile, allowed),
        }
    result.setdefault("browser_exit", None)
    result.setdefault("replaced", False)
    return result


def process(svg_path: Path) -> dict:
    final_png = svg_path.with_suffix(".png")
    row: dict = {
        "source_mmd": str(svg_path.with_suffix(".mmd").relative_to(ROOT)).replace("\\", "/"),
        "delivered_svg": str(svg_path.relative_to(ROOT)).replace("\\", "/"),
        "png": str(final_png.relative_to(ROOT)).replace("\\", "/"),
        "attempts": [],
        "ok": False,
        "failure": "",
    }
    margin = MARGIN
    best: dict | None = None
    for attempt in range(1, MAX_MARGIN_ATTEMPTS + 1):
        padding = pad_svg(svg_path, margin)
        png = render_png(svg_path, final_png, padding["canvas_width"], padding["canvas_height"])
        attempt_row = {"attempt": attempt, "padding": padding, "png": png}
        row["attempts"].append(attempt_row)
        if not png["rendered"]:
            row["failure"] = png["failure"]
            break
        edge = png["edge_check"]
        if edge.get("available") and not edge.get("ok"):
            margin *= 2  # 仍贴边 → 加大边距，重新加边距再渲（幂等，不会叠加）
            continue
        best = attempt_row
        break
    if best is not None:
        row.update(
            {
                "source_viewbox": best["padding"]["source_viewbox"],
                "delivered_viewbox": best["padding"]["padded_viewbox"],
                "margin_used": best["padding"]["margin"],
                "canvas_width": best["padding"]["canvas_width"],
                "canvas_height": best["padding"]["canvas_height"],
                "svg_rewritten": best["padding"]["svg_rewritten"],
                "browser_exit": best["png"]["browser_exit"],
                "png_width": best["png"].get("temp_png_width"),
                "png_height": best["png"].get("temp_png_height"),
                "png_bytes": best["png"].get("png_bytes"),
                "edge_check": best["png"]["edge_check"],
                "cleanup": best["png"]["cleanup"],
                "replaced": best["png"]["replaced"],
                "ok": True,
            }
        )
    if best is None and not row["failure"]:
        row["failure"] = "像素边界检查未通过（空白或贴边）；原 PNG 成品保留"
    return row


def main() -> int:
    if not CHROME.exists():
        print(f"找不到浏览器：{CHROME}")
        return 1
    rows = []
    for svg in sorted(FIG_DIR.glob("*.svg")):
        row = process(svg)
        rows.append(row)
        if row["ok"]:
            edge = row["edge_check"].get("edge_distances_px", "未安装 Pillow，未进行像素边界检查")
            print(
                f"OK  {row['delivered_svg']} 边距={row['margin_used']}px "
                f"画布={row['canvas_width']}x{row['canvas_height']} "
                f"PNG={row['png_width']}x{row['png_height']} 四边={edge}",
                flush=True,
            )
        else:
            print(f"BAD {row['delivered_svg']} {row['failure']}", flush=True)
    report = {
        "scope": (
            "就地给交付 SVG 补画布边距（幂等：按 data-t6-source-viewbox 归一化后再加），"
            "并由最终 SVG 导出 PNG（唯一临时输出 + 签名/尺寸/边界校验后原子替换）"
        ),
        "browser": str(CHROME),
        "scale": SCALE,
        "base_margin": MARGIN,
        "max_margin_attempts": MAX_MARGIN_ATTEMPTS,
        "idempotent_note": (
            "反复运行不会叠加边距：每次都以 data-t6-source-viewbox 记录的 mermaid 原始 viewBox 为基准；"
            "mermaid 重新生成 SVG（无标记）时视为首次加边距。"
        ),
        "cleanup_note": "只清理本次 mkdtemp 返回的确切 work/profile 路径，且校验其在预期临时目录内；不扫描旧目录。",
        "figures": rows,
        "passed": bool(rows) and all(row["ok"] for row in rows),
        "failure_policy": "任一张失败：保留原成品并在本文件记失败原因，不把失败说成成功。",
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": report["passed"], "count": len(rows)}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
