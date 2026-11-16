"""交付 SVG「直接打开」核验：像用户那样用浏览器**直接打开 .svg 文件**，检查是否完整不裁切。

与 `T6-图渲染.py` 的区别：那里是「SVG 内联进 HTML 再截图」（生成 PNG 的路径），
这里是**把 .svg 当作文档本身打开**（用户双击/导入时的真实路径），因此能独立证明交付 SVG 自带边距够用。

判据：①浏览器退出码 0；②截图尺寸 == 交付 SVG 画布尺寸；③非白内容外接框到画布四边的距离 ≥ 20 px。

用法（工作目录任意；需要本机 Chrome 与 Pillow）：
    python docs/实施/验证/T6-SVG直开核验.py

写入：`docs/实施/证据/T6-第35轮-SVG直开核验.json`；临时 profile 只删本次创建的确切路径。
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path


def _project_root() -> Path:
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "manage.py").exists() and (candidate / "docs").is_dir():
            return candidate
    raise SystemExit(f"找不到项目根（从 {__file__} 向上未发现 manage.py）")


ROOT = _project_root()
FIG = ROOT / "docs/实施/T6-准备阶段/图"
RENDER_EVIDENCE = ROOT / "docs/实施/证据/T6-第35轮-图渲染.json"
EVIDENCE = ROOT / "docs/实施/证据/T6-第35轮-SVG直开核验.json"
CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
MIN_EDGE_PX = 20


def _safe_rmtree(path: Path, allowed: tuple[Path, ...]) -> bool:
    resolved = path.resolve(strict=False)
    if not any(resolved.is_relative_to(root.resolve(strict=False)) for root in allowed):
        return False
    shutil.rmtree(resolved, ignore_errors=True)
    return not resolved.exists()


def main() -> int:
    from PIL import Image  # 缺 Pillow 就直接失败，不假装通过

    if not CHROME.exists():
        print(f"找不到浏览器：{CHROME}")
        return 1
    canvases = {
        Path(row["delivered_svg"]).name: (row["canvas_width"], row["canvas_height"])
        for row in json.loads(RENDER_EVIDENCE.read_text(encoding="utf8"))["figures"]
    }
    temp_root = Path(tempfile.gettempdir())
    rows = []
    for svg in sorted(FIG.glob("*.svg")):
        width, height = canvases[svg.name]
        profile = Path(tempfile.mkdtemp(prefix="t6_svgopen_"))
        shot_dir = Path(tempfile.mkdtemp(prefix="t6_svgopen_"))
        allowed = (temp_root, profile, shot_dir)
        png = shot_dir / f"{svg.stem}.png"
        row = {"svg": svg.name, "canvas": [width, height], "ok": False, "failure": ""}
        try:
            done = subprocess.run(
                [
                    str(CHROME), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    "--no-sandbox", "--no-first-run", "--no-default-browser-check",
                    "--disable-extensions", "--disable-crash-reporter", "--disable-breakpad",
                    f"--user-data-dir={profile}", f"--window-size={width},{height}",
                    "--virtual-time-budget=3000", f"--screenshot={png}", svg.as_uri(),
                ],
                capture_output=True, text=True, timeout=180,
            )
            row["browser_exit"] = done.returncode
            if done.returncode != 0 or not png.exists():
                row["failure"] = f"浏览器退出码 {done.returncode} 或截图未生成"
            else:
                raw = png.read_bytes()
                ok_sig = raw[:8] == b"\x89PNG\r\n\x1a\n"
                iw, ih = struct.unpack(">II", raw[16:24]) if ok_sig else (0, 0)
                row["screenshot"] = [iw, ih]
                row["png_signature_ok"] = ok_sig
                if not ok_sig or (iw, ih) != (width, height):
                    row["failure"] = f"截图尺寸与画布不符：{iw}x{ih} != {width}x{height}"
                else:
                    with Image.open(png) as image:
                        rgb = image.convert("RGB")
                        pixels = rgb.load()
                        min_x, min_y, max_x, max_y = iw, ih, -1, -1
                        for y in range(ih):
                            for x in range(iw):
                                r, g, b = pixels[x, y]
                                if r < 250 or g < 250 or b < 250:
                                    min_x = min(min_x, x); max_x = max(max_x, x)
                                    min_y = min(min_y, y); max_y = max(max_y, y)
                    if max_x < 0:
                        row["failure"] = "整张截图是白的"
                    else:
                        distances = {
                            "left": min_x, "top": min_y,
                            "right": iw - 1 - max_x, "bottom": ih - 1 - max_y,
                        }
                        row["edge_distances_px"] = distances
                        row["min_edge_px"] = min(distances.values())
                        row["ok"] = row["min_edge_px"] >= MIN_EDGE_PX
                        if not row["ok"]:
                            row["failure"] = f"内容贴边：最小边距 {row['min_edge_px']} px"
        except Exception as exc:  # noqa: BLE001
            row["failure"] = f"{type(exc).__name__}: {exc}"
        finally:
            row["cleanup"] = {
                "profile": _safe_rmtree(profile, allowed),
                "shot_dir": _safe_rmtree(shot_dir, allowed),
            }
        rows.append(row)
        status = "OK " if row["ok"] else "BAD"
        detail = (
            f"画布={row['canvas'][0]}x{row['canvas'][1]} 截图={row.get('screenshot')} "
            f"四边={row.get('edge_distances_px')}"
            if row["ok"] else row["failure"]
        )
        print(f"{status} {row['svg']} {detail}", flush=True)

    report = {
        "scope": "交付 SVG 以浏览器**直接打开**（.svg 作为文档本身）时是否完整不裁切",
        "browser": str(CHROME),
        "min_edge_px_required": MIN_EDGE_PX,
        "figures": rows,
        "passed": bool(rows) and all(row["ok"] for row in rows),
        "note": "与 PNG 生成路径不同：这里不经过任何 HTML 包装，直接打开 .svg 文件。",
    }
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"passed": report["passed"], "count": len(rows)}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
