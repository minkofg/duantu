"""第27轮真实浏览器截图与布局度量（headless Chrome，隔离库）。

做法：
1. 建隔离临时库（不碰主库），迁移并导入合成样例资料；
2. 用完整请求栈渲染每页 HTML（真实中间件/模板/静态标签），写成临时 .html，
   注入 `<base href="http://127.0.0.1:PORT/">` 让真实 CSS/JS 从本机静态服务器加载；
3. headless Chrome 按 1440x900 与 390x844 各截一张 PNG（真实渲染，非拼接）；
4. 另用一个 iframe 度量页做**真实布局度量**（横向溢出、首屏是否看得到「下一步」），
   用 `--dump-dom` 取回结果。

限制（如实说明）：本机没有浏览器自动化工具，因此**没有通过浏览器完成登录表单交互**；
登录态页面由隔离库会话渲染后交给真实 Chrome 渲染。

用法：python docs/实施/验证/T5-第27轮截图.py
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
OUT_DIR = ROOT / "docs/实施/证据/T5-第27轮截图"
EVIDENCE = ROOT / "docs/实施/证据/T5-第27轮-截图与布局度量.json"
PY = ROOT / ".venv/Scripts/python.exe"
CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
PASSWORD = "Demo-Try-2026-27"
VIEWPORTS = {"desktop1440": (1440, 900), "mobile390": (390, 844)}
PAGES = (
    ("01-home", "/"),
    ("02-guide", "/guide/"),
    ("03-candidates", "/planning/candidates/"),
    ("04-trips", "/planning/trips/"),
    ("05-workbench", "/planning/trips/1/"),
    ("06-compare", "/planning/trips/1/compare/1/"),
    ("07-execution", "/execution/trips/1/"),
    ("08-public", "/share/"),
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def build_state(work: Path) -> dict:
    """在隔离库里把状态跑到「已采用 + 执行中」，返回每页渲染好的 HTML。"""

    sys.path.insert(0, str(work))
    sys.path.insert(0, str(ROOT))
    os.environ["DJANGO_SETTINGS_MODULE"] = "t5_shot_settings"
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["DEEPSEEK_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-KEY.json")
    os.environ["AMAP_CONFIG_PATH"] = str(ROOT / "review-NO-REAL-AMAP.json")
    os.environ.pop("DEEPSEEK_PRICE_JSON", None)

    import django

    django.setup()

    from django.core.management import call_command
    from django.test import Client

    call_command("migrate", interactive=False, verbosity=0)
    call_command("import_synthetic_catalog", verbosity=0)

    client = Client()
    guest_pages = {}
    for label, path in PAGES:
        if label in ("01-home", "02-guide", "08-public"):
            guest_pages[label] = client.get(path).content.decode("utf8")

    client.post(
        "/accounts/register/",
        {
            "username": "tryuser",
            "nickname": "试用用户",
            "password1": PASSWORD,
            "password2": PASSWORD,
        },
    )
    for code in ("SYN-A", "SYN-B"):
        client.post("/planning/candidates/", {"action": "add", "place_code": code})
    client.post("/planning/candidates/", {"action": "toggle_must", "place_code": "SYN-A"})
    client.post(
        "/planning/trips/new/", {"name": "试用行程·单日", "trip_date": "2026-10-31"}
    )
    from planning.models import Trip

    def current_revision() -> str:
        return str(Trip.objects.get(pk=1).revision)

    conditions = {
        "origin_code": "SYN-O0",
        "depart": "09:00:00",
        "deadline": "18:00:00",
        "budget_yuan": "100",
        "interest_tags": ["历史", "自然"],
    }
    client.post("/planning/trips/1/conditions/review/", {**conditions, "expected_revision": current_revision()})
    client.post("/planning/trips/1/conditions/", {**conditions, "expected_revision": current_revision()})
    from planning import search_services

    params = search_services.DEFAULT_PARAMS.as_dict()
    client.post(
        "/planning/trips/1/ga-search/",
        {"expected_revision": current_revision(), "request_key": "shot-ga-1", **params},
    )
    preview_id = Trip.objects.get(pk=1).previews.order_by("-pk").first().pk
    client.post(
        "/planning/trips/1/adopt/",
        {
            "preview_id": str(preview_id),
            "expected_revision": current_revision(),
            "request_key": "shot-adopt-1",
        },
    )
    client.post(
        "/execution/trips/1/start/",
        {"expected_revision": current_revision(), "request_key": "shot-start-1"},
    )

    pages = dict(guest_pages)
    for label, path in PAGES:
        if label not in pages:
            pages[label] = client.get(path).content.decode("utf8")
    return pages


def write_snapshots(pages: dict, out_dir: Path, base: str) -> dict:
    written = {}
    for label, html in pages.items():
        html = html.replace("<head>", f'<head>\n  <base href="{base}/">', 1)
        path = out_dir / f"{label}.html"
        path.write_text(html, encoding="utf8")
        written[label] = path
    return written


def harness(snapshot: Path, width: int, height: int, out: Path) -> str:
    """iframe 度量页：在真实浏览器里量横向溢出与首屏可见性。"""

    out.write_text(
        f"""<!doctype html><html><head><meta charset="utf-8"><title>measure</title></head><body>
<iframe id="frame" src="{snapshot.as_uri()}" style="width:{width}px;height:{height}px;border:0"></iframe>
<pre id="out">pending</pre>
<script>
window.addEventListener('load', function () {{
  setTimeout(function () {{
    try {{
      var doc = document.getElementById('frame').contentDocument;
      var root = doc.documentElement;
      var nextStep = doc.querySelector('.next-step');
      var steps = doc.querySelector('.steps');
      var result = {{
        scrollWidth: root.scrollWidth,
        innerWidth: {width},
        overflow: root.scrollWidth - {width},
        nextStepVisible: nextStep ? (nextStep.getBoundingClientRect().top < {height}) : null,
        nextStepTop: nextStep ? Math.round(nextStep.getBoundingClientRect().top) : null,
        stepsVisible: steps ? (steps.getBoundingClientRect().top < {height}) : null,
        primaryButtons: doc.querySelectorAll('.btn-primary, .btn-success, .hero .btn-light').length,
        title: doc.title
      }};
      document.getElementById('out').textContent = 'RESULT:' + JSON.stringify(result);
    }} catch (error) {{
      document.getElementById('out').textContent = 'RESULT:' + JSON.stringify({{error: String(error)}});
    }}
  }}, 300);
}});
</script></body></html>""",
        encoding="utf8",
    )
    return out.as_uri()


def run_chrome(url: str, size: tuple[int, int], *, screenshot: Path | None, dump: bool = False) -> str:
    profile = Path(tempfile.mkdtemp(prefix="t5_chrome_"))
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
        "--allow-file-access-from-files",
        "--force-device-scale-factor=1",
        f"--user-data-dir={profile}",
        f"--window-size={size[0]},{size[1]}",
        "--virtual-time-budget=5000",
    ]
    if screenshot is not None:
        command.append(f"--screenshot={screenshot}")
    if dump:
        command.append("--dump-dom")
    command.append(url)
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=180)
        return done.stdout
    finally:
        for path in sorted(profile.rglob("*"), reverse=True):
            try:
                path.unlink() if path.is_file() else path.rmdir()
            except OSError:
                pass
        try:
            profile.rmdir()
        except OSError:
            pass


def main() -> int:
    if not CHROME.exists():
        print(json.dumps({"error": f"找不到浏览器：{CHROME}"}, ensure_ascii=False))
        return 1
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="t5_shot_"))
    db = work / "isolated.sqlite3"
    (work / "t5_shot_settings.py").write_text(
        "from config.settings import *  # noqa: F401,F403\n"
        f'DATABASES["default"]["NAME"] = r"{db}"\n',
        encoding="utf8",
    )

    port = free_port()
    static = subprocess.Popen(
        [str(PY), "-B", "-X", "utf8", "-m", "http.server", str(port), "--bind", "127.0.0.1",
         "--directory", str(ROOT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    results: list[dict] = []
    metrics: list[dict] = []
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                import time

                time.sleep(0.2)

        pages = build_state(work)
        snapshots = write_snapshots(pages, work, base)

        for label, path in PAGES:
            for name, size in VIEWPORTS.items():
                png = OUT_DIR / f"{label}-{name}.png"
                run_chrome(snapshots[label].as_uri(), size, screenshot=png)
                ok = png.exists() and png.stat().st_size > 5000
                results.append(
                    {
                        "page": label,
                        "path": path,
                        "viewport": name,
                        "size": f"{size[0]}x{size[1]}",
                        "png": str(png),
                        "bytes": png.stat().st_size if png.exists() else 0,
                        "ok": bool(ok),
                    }
                )
                print(f"{'OK ' if ok else 'BAD'} {label} {name} {png.stat().st_size if png.exists() else 0}", flush=True)

                measure_page = work / f"measure-{label}-{name}.html"
                url = harness(snapshots[label], size[0], size[1], measure_page)
                dom = run_chrome(url, size, screenshot=None, dump=True)
                match = re.search(r"RESULT:(\{.*?\})</pre>", dom, re.S)
                if match:
                    payload = json.loads(match.group(1))
                    payload.update({"page": label, "viewport": name})
                    metrics.append(payload)
                else:
                    metrics.append({"page": label, "viewport": name, "error": "no result"})
    finally:
        static.terminate()
        try:
            static.wait(timeout=10)
        except subprocess.TimeoutExpired:
            static.kill()
        for path in sorted(work.rglob("*"), reverse=True):
            try:
                path.unlink() if path.is_file() else path.rmdir()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass

    overflow = [m for m in metrics if isinstance(m.get("overflow"), int) and m["overflow"] > 1]
    report = {
        "browser": str(CHROME),
        "scope": "隔离临时库渲染 + 真实 Chrome 渲染；未调用真实 AI/地图",
        "screenshots": results,
        "screenshots_ok": sum(1 for item in results if item["ok"]),
        "screenshots_total": len(results),
        "metrics": metrics,
        "horizontal_overflow": overflow,
        "verdict": "PASS" if all(item["ok"] for item in results) and not overflow else "CHECK",
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({k: report[k] for k in ("screenshots_ok", "screenshots_total", "verdict")}, ensure_ascii=False))
    print(json.dumps(overflow, ensure_ascii=False))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
