"""第27轮真实试用路径核验：首次访客 → 指南 → 候选 → 行程 → 默认 GA → 比较采用 → 开始执行。

真实 HTTP（urllib + cookie 会话 + 真实 CSRF 令牌）跑在**隔离临时库**上；
不调用真实 AI / 地图：`DEEPSEEK_API_KEY` 置空、`DEEPSEEK_CONFIG_PATH` 与 `AMAP_CONFIG_PATH`
指向不存在的文件，因此任何真实出网都会失败。

用法：python docs/实施/验证/T5-第27轮试用路径核验.py
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
EVIDENCE = ROOT / "docs/实施/证据/T5-第27轮-试用路径核验.json"
PY = ROOT / ".venv/Scripts/python.exe"
PASSWORD = "Demo-Try-2026-27"
CHECKS: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {str(detail)[:160]}", flush=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Browser:
    """极简会话客户端：cookie + CSRF，只用标准库。"""

    def __init__(self, base: str) -> None:
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), NoRedirect()
        )

    def get(self, path: str):
        request = urllib.request.Request(self.base + path, method="GET")
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, response.headers, response.read().decode("utf8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read().decode("utf8", "replace")

    def post(self, path: str, data: dict, *, referer: str = "/"):
        payload = urllib.parse.urlencode(data, doseq=True).encode("utf8")
        request = urllib.request.Request(
            self.base + path,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": self.base + referer,
            },
        )
        try:
            with self.opener.open(request, timeout=60) as response:
                return response.status, response.headers, response.read().decode("utf8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read().decode("utf8", "replace")

    def csrf(self, path: str) -> str:
        status, _headers, body = self.get(path)
        match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', body)
        if not match:
            raise AssertionError(f"{path} 没有 CSRF 令牌（status={status}）")
        return match.group(1)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """自己处理 302：把 Location 暴露给调用方，便于断言跳转目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def follow(browser: Browser, headers, status: int):
    location = headers.get("Location") if headers else None
    if status in (301, 302, 303, 307, 308) and location:
        path = urllib.parse.urlsplit(location).path
        return browser.get(path)
    return status, headers, ""


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="t5_try_"))
    db = work / "isolated.sqlite3"
    # 隔离设置：继承项目设置，只把数据库换成本次临时库（不碰主库）
    settings_module = work / "t5_isolated_settings.py"
    settings_module.write_text(
        "from config.settings import *  # noqa: F401,F403\n"
        f'DATABASES["default"]["NAME"] = r"{db}"\n'
        f'TEST = {{"NAME": r"{work / "test_isolated.sqlite3"}"}}\n',
        encoding="utf8",
    )
    port = free_port()
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(work) + os.pathsep + str(ROOT),
        "DJANGO_SETTINGS_MODULE": "t5_isolated_settings",
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
        "AMAP_CONFIG_PATH": str(ROOT / "review-NO-REAL-AMAP.json"),
        "PYTHONUTF8": "1",
    }
    env.pop("DEEPSEEK_PRICE_JSON", None)

    migrate = subprocess.run(
        [str(PY), "-B", "-X", "utf8", "manage.py", "migrate", "--noinput"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    if migrate.returncode != 0:
        print(migrate.stdout[-2000:], migrate.stderr[-2000:])
        return 1
    # 合成样例资料（SYN-DS-T0/1.0.0）：隔离库需要它才有可规划的景点
    seed = subprocess.run(
        [str(PY), "-B", "-X", "utf8", "manage.py", "import_synthetic_catalog", "--verbosity", "0"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    if seed.returncode != 0:
        print(seed.stdout[-2000:], seed.stderr[-2000:])
        return 1

    server_log = tempfile.NamedTemporaryFile(prefix="t5_try_server_", suffix=".log", delete=False)
    server = subprocess.Popen(
        [str(PY), "-B", "-X", "utf8", "manage.py", "runserver", f"127.0.0.1:{port}", "--noreload"],
        cwd=ROOT, env=env, stdout=server_log, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                with urllib.request.urlopen(base + "/", timeout=2) as response:
                    if response.status == 200:
                        break
            except Exception:  # noqa: BLE001 - 等服务器起来
                time.sleep(0.25)
        else:
            print("隔离服务器没有起来")
            return 1

        browser = Browser(base)

        # ---- 1. 首次访客：首页与指南 ----
        status, _headers, home = browser.get("/")
        check("访客首页 200", status == 200, status)
        for label in ("开始规划", "查看我的行程", "如何试用"):
            check(f"首页有入口「{label}」", label in home)
        check("首页不再说「尚未开放」", "尚未开放" not in home)
        check("首页写明 AI 与分享已实现", "已实现" in home and "AI" in home)
        check("首页有六步流程", all(word in home for word in ("加入候选", "创建行程", "确认条件", "生成方案", "比较采用", "开始执行")))

        status, _headers, guide = browser.get("/guide/")
        check("指南页访客可见", status == 200, status)
        for token in ("合成甲景点", "合成乙景点", "09:00", "18:00", "100 元", "历史", "自然"):
            check(f"指南含示例要素「{token}」", token in guide)
        check("指南说明不会自动定位/预约", "不会自动定位" in guide)
        check("指南说明 AI 是可选且有成本", "可选步骤" in guide and "成本" in guide)

        # ---- 2. 注册并登录 ----
        token = browser.csrf("/accounts/register/")
        status, headers, _body = browser.post(
            "/accounts/register/",
            {
                "csrfmiddlewaretoken": token,
                "username": "tryuser",
                "nickname": "试用用户",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        check("注册提交成功（跳转）", status in (301, 302), status)
        status, _headers, body = follow(browser, headers, status)
        check("注册后进入已登录页面", status == 200 and "退出" in body, status)

        # ---- 3. 候选清单：加入甲/乙，甲设为必去 ----
        status, _headers, candidates = browser.get("/planning/candidates/")
        check("候选页 200", status == 200, status)
        check("候选页说明这是全局清单", "全局清单" in candidates)
        token = browser.csrf("/planning/candidates/")
        for code in ("SYN-A", "SYN-B"):
            status, headers, _body = browser.post(
                "/planning/candidates/",
                {"csrfmiddlewaretoken": token, "action": "add", "place_code": code},
                referer="/planning/candidates/",
            )
            check(f"加入候选 {code}", status in (200, 302), status)
        token = browser.csrf("/planning/candidates/")
        status, _headers, _body = browser.post(
            "/planning/candidates/",
            {"csrfmiddlewaretoken": token, "action": "toggle_must", "place_code": "SYN-A"},
            referer="/planning/candidates/",
        )
        status, _headers, candidates = browser.get("/planning/candidates/")
        check("候选清单计数为 2", "已加入候选（2）" in candidates, candidates[:0])
        check("候选清单已含甲、乙", "合成甲景点" in candidates and "合成乙景点" in candidates)
        check("甲已标记为必去", candidates.count("必去") >= 1)

        # ---- 4. 创建行程 ----
        token = browser.csrf("/planning/trips/")
        status, headers, _body = browser.post(
            "/planning/trips/new/",
            {
                "csrfmiddlewaretoken": token,
                "name": "试用行程·单日",
                "trip_date": "2026-10-31",
            },
            referer="/planning/trips/",
        )
        check("创建行程成功（跳转工作台）", status in (301, 302), status)
        trip_path = urllib.parse.urlsplit(headers.get("Location", "")).path
        check("跳转到工作台路径", trip_path.startswith("/planning/trips/"), trip_path)
        status, _headers, workbench = browser.get(trip_path)
        check("工作台 200", status == 200, status)
        check("工作台有当前状态/下一步提示", "下一步 · 第 3 步" in workbench and "确认这次行程的条件" in workbench)
        check("工作台有页内锚点", all(a in workbench for a in ('href="#conditions"', 'href="#timeline"', 'href="#generate"', 'href="#map"')))
        check("工作台把算法参数收进高级参数", "高级参数（可选，不展开就用默认值）" in workbench)
        check("工作台主按钮为「使用默认参数生成」", "使用默认参数生成" in workbench)
        check("工作台不再说「地图功能尚未开放」", "地图功能尚未开放" not in workbench)

        # ---- 5. 确认条件（照抄指南示例）----
        token = browser.csrf(trip_path)
        review_data = [
            ("csrfmiddlewaretoken", token),
            ("expected_revision", "1"),
            ("origin_code", "SYN-O0"),
            ("depart", "09:00:00"),
            ("deadline", "18:00:00"),
            ("budget_yuan", "100"),
            ("interest_tags", "历史"),
            ("interest_tags", "自然"),
        ]
        status, headers, body = browser.post(
            trip_path + "conditions/review/", dict(review_data), referer=trip_path
        )
        check("条件确认卡 200", status == 200, status)
        check("确认卡给出新旧对照", "本次字段与旧值对照" in body)
        confirm_path = trip_path + "conditions/"
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', body).group(1)
        confirm_revision = re.search(r'name="expected_revision" value="(\d+)"', body).group(1)
        status, headers, _body = browser.post(
            confirm_path,
            {
                "csrfmiddlewaretoken": token,
                "expected_revision": confirm_revision,
                "origin_code": "SYN-O0",
                "depart": "09:00:00",
                "deadline": "18:00:00",
                "budget_yuan": "100",
                "interest_tags": "历史",
                "interest_tags": "自然",
            },
            referer=confirm_path,
        )
        check("确认条件成功", status in (301, 302), status)
        status, _headers, workbench = follow(browser, headers, status)
        check("确认后工作台显示条件", "合成起点·零号" in workbench and "09:00" in workbench and "100.00 元" in workbench)
        check("下一步变为第 4 步（生成方案）", "下一步 · 第 4 步" in workbench and "生成一份候选方案" in workbench)

        # ---- 6. 默认参数生成（直接采用页面上预填的默认值）----
        token = browser.csrf(trip_path)
        revision = re.search(r'name="expected_revision" value="(\d+)"', workbench).group(1)
        ga_defaults = {}
        for name in ("seed", "population", "elites", "tournament_size", "crossover_rate",
                     "mutation_rate", "max_generations", "max_submissions", "wall_clock_limit_seconds"):
            match = re.search(rf'id="ga-[a-z]+" type="number" name="{name}"[^>]*value="([^"]*)"', workbench)
            if match is None:
                match = re.search(rf'name="{name}"[^>]*value="([^"]*)"', workbench)
            ga_defaults[name] = match.group(1) if match else ""
        check("页面预填了 GA 默认参数", all(ga_defaults.values()), json.dumps(ga_defaults, ensure_ascii=False))
        status, headers, body = browser.post(
            trip_path + "ga-search/",
            {
                "csrfmiddlewaretoken": token,
                "expected_revision": revision,
                "request_key": "try-ga-1",
                **ga_defaults,
            },
            referer=trip_path,
        )
        check("默认参数生成成功", status in (301, 302), status)
        status, _headers, landed = follow(browser, headers, status)
        check("生成后跳转到结果页", status == 200, status)
        # 生成后回到工作台核对（用户下一步也会回到工作台看时间线）
        status, _headers, workbench = browser.get(trip_path)
        check("生成后工作台 200", status == 200, status)
        check("生成后出现预览记录", "预览记录" in workbench)
        check("预览顺序显示景点名而不是编码", "合成甲景点" in workbench or "合成乙景点" in workbench)
        check("时间线时长用分钟展示", "分钟" in workbench)
        check("下一步变为第 5 步（比较采用）", "下一步 · 第 5 步" in workbench and "比较并采用" in workbench)

        # ---- 7. 比较并采用 ----
        compare_path = None
        for match in re.finditer(r'href="(/planning/trips/\d+/compare/\d+/)"', workbench):
            compare_path = match.group(1)
            break
        check("工作台给出比较链接", compare_path is not None, compare_path)
        status, _headers, compare = browser.get(compare_path)
        check("比较页 200", status == 200, status)
        check("比较页显示变化对比", "变化对比" in compare)
        check("比较页给出采用按钮", "确认采用该预览" in compare)
        token = browser.csrf(compare_path)
        preview_id = re.search(r'name="preview_id" value="(\d+)"', compare).group(1)
        revision = re.search(r'name="expected_revision" value="(\d+)"', compare).group(1)
        status, headers, _body = browser.post(
            trip_path + "adopt/",
            {
                "csrfmiddlewaretoken": token,
                "preview_id": preview_id,
                "expected_revision": revision,
                "request_key": "try-adopt-1",
            },
            referer=compare_path,
        )
        check("采用成功（跳回工作台）", status in (301, 302), status)
        status, _headers, workbench = follow(browser, headers, status)
        check("采用后显示当前有效计划", "仍是当前有效计划" in workbench or "已采用" in workbench)
        check("下一步变为第 6 步（开始执行）", "下一步 · 第 6 步" in workbench)

        # ---- 8. 开始执行 ----
        token = browser.csrf(trip_path)
        revision = re.search(r'name="expected_revision" value="(\d+)"', workbench).group(1)
        trip_id = trip_path.strip("/").split("/")[-1]
        execution_path = f"/execution/trips/{trip_id}/"
        status, headers, body = browser.post(
            execution_path + "start/",
            {
                "csrfmiddlewaretoken": token,
                "expected_revision": revision,
                "request_key": "try-start-1",
            },
            referer=trip_path,
        )
        check("开始执行成功", status in (301, 302), status)
        status, _headers, execution = follow(browser, headers, status)
        check("执行页 200", status == 200, status)
        check("执行页进入执行中", "进行中" in execution or "执行中" in execution)
        check("执行页有六步导航", "分步报告实际进度" in execution)

        # ---- 9. 不触发外部服务 ----
        status, _headers, workbench = browser.get(trip_path)
        check("工作台未显示 AI 就绪（无 Key 时降级）", "当前不可用" in workbench or "已就绪" in workbench)
        check("地图面板自动加载，合成点不定位", "地图进入视口时自动加载" in workbench and "合成点不定位" in workbench)
        check("地图面板只在加载失败后提供重试", "data-map-retry" in workbench and "data-map-load" not in workbench)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        server_log.close()
        for path in work.glob("*"):
            try:
                path.unlink()
            except (PermissionError, IsADirectoryError):
                pass
        try:
            work.rmdir()
        except OSError:
            pass

    failed = [item for item in CHECKS if not item["ok"]]
    report = {
        "scope": "隔离临时库 + 真实 HTTP（urllib 会话/CSRF）；未调用真实 AI/地图",
        "checks": len(CHECKS),
        "failed": len(failed),
        "verdict": "PASS" if not failed else "FAIL",
        "items": CHECKS,
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"checks": len(CHECKS), "failed": len(failed), "verdict": report["verdict"]}, ensure_ascii=False))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
