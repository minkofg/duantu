"""T5 第二部分真实 HTTP 核验：地图状态、代理边界、待核实名录、工作台/公开页结构。

用 `urllib` + cookie jar 走真实 HTTP（不是 Django 测试客户端），对隔离临时库操作；
每次运行两种地图配置：`disabled`（未启用）与 `full`（假凭据、服务端禁止真实出网）。

**不检查字符串就算通过**：这里核对的是真实的 DOM 结构（容器元素、状态属性、
内联 JSON 载荷、联动属性）与真实的 HTTP 状态码/响应头。

输出：`docs/实施/证据/T5-本地地图资料-HTTP流程.json`
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(r"D:\ai\deepseek\毕业设计")
PY = ROOT / ".venv/Scripts/python.exe"
PORT = "8745"
BASE = f"http://127.0.0.1:{PORT}"
PASSWORD = "Flow0rd!2026"
EVIDENCE = ROOT / "docs/实施/证据/T5-本地地图资料-HTTP流程.json"

PUBLIC_KEY = "FAKE-JS-API-KEY-public-ok"
PRIVATE_WS_KEY = "FAKE-WS-KEY-must-not-leak"
PRIVATE_JS_CODE = "FAKE-JS-CODE-must-not-leak"

steps: list[dict] = []
checks: list[dict] = []


class RedirectRecorder(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        self.hops: list[dict] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops.append({"code": code, "location": newurl.replace(BASE, "")})
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Session:
    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.recorder = RedirectRecorder()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), self.recorder
        )
        self.last_step: dict = {}

    def request(self, method: str, path: str, data: dict | None = None, *, note: str = ""):
        url = BASE + path
        body = urllib.parse.urlencode(data, doseq=True).encode("utf-8") if data else None
        request = urllib.request.Request(url, data=body, method=method)
        if body:
            request.add_header("Content-Type", "application/x-www-form-urlencoded")
        self.recorder.hops = []
        try:
            response = self.opener.open(request, timeout=60)
            status, text = response.status, response.read().decode("utf-8", "replace")
            headers = dict(response.headers)
            final = response.geturl()
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read().decode("utf-8", "replace")
            headers = dict(exc.headers or {})
            final = url
        hops = list(self.recorder.hops)
        step = {
            "method": method,
            "path": path,
            "first_status": hops[0]["code"] if hops else status,
            "status": status,
            "redirects": hops,
            "final": final.replace(BASE, ""),
            "note": note,
        }
        steps.append(step)
        self.last_step = step
        return status, text, headers

    def get(self, path: str, *, note: str = ""):
        return self.request("GET", path, note=note)

    def post(self, path: str, data: dict, *, note: str = ""):
        return self.request("POST", path, data, note=note)

    def token(self, path: str) -> str:
        _status, text, _headers = self.get(path, note="取 CSRF 令牌")
        match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', text)
        if match is None:
            raise AssertionError(f"{path} 页面没有 CSRF 令牌")
        return match.group(1)

    def post_form(self, page_path: str, action_path: str, data: dict, *, note: str = ""):
        payload = {"csrfmiddlewaretoken": self.token(page_path)}
        payload.update(data)
        return self.post(action_path, payload, note=note)

    def login(self, username: str) -> None:
        status, _text, _headers = self.post_form(
            "/accounts/login/", "/accounts/login/",
            {"username": username, "password": PASSWORD}, note=f"{username} 登录",
        )
        if status not in (200, 302):
            raise AssertionError(f"{username} 登录失败：{status}")


def panel_state(html: str) -> str | None:
    match = re.search(r'data-map-panel[^>]*data-map-state="([^"]+)"', html, re.S)
    return match.group(1) if match else None


def panel_attrs(html: str) -> dict:
    match = re.search(r"<section[^>]*data-map-panel.*?>", html, re.S)
    if not match:
        return {}
    tag = match.group(0)
    attrs: dict = {}
    for name in ("data-map-state", "data-map-service-host", "data-map-service-ready", "data-map-data-url", "data-map-sdk-url"):
        found = re.search(rf'{name}="([^"]*)"', tag)
        attrs[name] = found.group(1) if found else None
    return attrs


def payload_from_page(html: str) -> dict | None:
    match = re.search(
        r'<script id="map-panel-data" type="application/json">(.*?)</script>', html, re.S
    )
    if not match:
        return None
    return json.loads(match.group(1))


def wait_for_server(process: subprocess.Popen, deadline: float = 90.0) -> None:
    start = time.time()
    while time.time() - start < deadline:
        if process.poll() is not None:
            raise AssertionError("隔离服务器提前退出")
        try:
            with urllib.request.urlopen(BASE + "/", timeout=2) as response:
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    raise AssertionError("隔离服务器未在时限内就绪")


def run_mode(mode: str, checks_for_mode: list[dict]) -> None:
    handle = tempfile.NamedTemporaryFile(prefix=f"t5_flow_{mode}_", suffix=".sqlite3", delete=False)
    handle.close()
    db = Path(handle.name)
    db.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "T5_FLOW_DB": str(db),
        "T5_FLOW_PASSWORD": PASSWORD,
        "T5_FLOW_PORT": PORT,
        "T5_AMAP_MODE": mode,
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
    }
    env.pop("DEEPSEEK_PRICE_JSON", None)

    # 服务器日志写文件而不是管道：管道缓冲区填满会阻塞服务器进程
    log_path = Path(tempfile.gettempdir()) / f"t5-flow-server-{mode}.log"
    log_handle = log_path.open("w", encoding="utf-8")
    server = subprocess.Popen(
        [str(PY), "-B", "-X", "utf8", str(ROOT / "docs/实施/验证/T5-flow-server.py")],
        cwd=ROOT, env=env, stdout=log_handle, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )
    try:
        try:
            wait_for_server(server)
        except AssertionError:
            log_handle.flush()
            print("--- server log tail ---")
            print(log_path.read_text(encoding="utf-8")[-3000:])
            raise
        alice, bob = Session(), Session()
        alice.login("alice")
        bob.login("bob")

        # ---------- 名录：待核实区域可见、合成区仍标注合成 ----------
        status, catalog_html, _headers = bob.get("/catalog/", note="浏览景点资料")
        checks_for_mode.append(
            {
                "check": "景点资料页分区展示待核实真实名录",
                "ok": status == 200
                and "待核实真实名录（不可规划）" in catalog_html
                and "长沙世界之窗" in catalog_html
                and "合成夹具" in catalog_html,
            }
        )
        status, detail_html, _headers = bob.get("/catalog/place/CS-REAL-01/", note="待核实景点详情")
        checks_for_mode.append(
            {
                "check": "待核实详情显示来源链接/核验日期/坐标未核实",
                "ok": status == 200
                and "hunan.gov.cn" in detail_html
                and "核验日期" in detail_html
                and "坐标未核实" in detail_html,
            }
        )
        status, _text, _headers = bob.get("/planning/candidates/", note="候选清单")
        candidates_html = _text
        checks_for_mode.append(
            {
                "check": "待核实景点不进入候选清单",
                "ok": status == 200 and "长沙世界之窗" not in candidates_html and "SYN-A" in candidates_html,
            }
        )

        # ---------- 工作台：地图面板结构 + 状态 + 载荷 ----------
        status, _text, _headers = alice.post_form(
            "/planning/trips/", "/planning/trips/new/",
            {"name": "T5 地图核验行程", "trip_date": "2026-10-24"}, note="alice 新建行程",
        )
        trip_id = int(re.search(r"/planning/trips/(\d+)/", alice.last_step["final"]).group(1))
        page = f"/planning/trips/{trip_id}/"
        status, workbench, _headers = alice.get(page, note="打开工作台")
        attrs = panel_attrs(workbench)
        payload = payload_from_page(workbench)
        checks_for_mode.append(
            {
                "check": "工作台有真实地图容器与手动加载按钮",
                "ok": status == 200
                and 'data-map-canvas' in workbench
                and 'data-map-load' in workbench
                and 'data-map-refresh' in workbench,
            }
        )
        checks_for_mode.append(
            {
                "check": "地图状态属性与配置一致",
                "ok": attrs.get("data-map-state") == ("ready" if mode == "full" else "disabled"),
            }
        )
        checks_for_mode.append(
            {
                "check": "SDK 地址只在启用时出现，且只含公开 JS Key",
                "ok": (
                    (attrs.get("data-map-sdk-url") is None and mode == "disabled")
                    or (
                        mode == "full"
                        # HTML 属性里的 & 会被转义成 &amp;，浏览器会解码回 &，这里按解码后的形式比较
                        and attrs.get("data-map-sdk-url", "")
                        .replace("&amp;", "&")
                        .startswith("https://webapi.amap.com/maps?v=2.0&key=")
                        and PUBLIC_KEY in attrs.get("data-map-sdk-url", "")
                    )
                ),
            }
        )
        checks_for_mode.append(
            {
                "check": "私有 Web Service Key 与安全密钥不出现在页面",
                "ok": PRIVATE_WS_KEY not in workbench and PRIVATE_JS_CODE not in workbench,
            }
        )
        checks_for_mode.append(
            {
                "check": "同源代理挂载点已声明（启用时）",
                "ok": (mode == "disabled") or attrs.get("data-map-service-host") == "/maps/_AMapService",
            }
        )
        checks_for_mode.append(
            {
                "check": "内联载荷标明路线展示不可用且合成节点不定位",
                "ok": payload is not None
                and payload.get("route_display") == "unavailable"
                and payload.get("points") == []
                and payload.get("region", {}).get("name") == "长沙",
            }
        )

        # ---------- 地图状态接口与数据接口 ----------
        status, body, _headers = bob.get("/maps/status/", note="地图状态接口")
        checks_for_mode.append(
            {
                "check": "状态接口不含私有凭据",
                "ok": status == 200 and PRIVATE_WS_KEY not in body and PRIVATE_JS_CODE not in body
                and ("\"sdk_ready\": true" in body if mode == "full" else "\"sdk_ready\": false" in body),
            }
        )
        status, body, _headers = bob.get(f"/maps/trips/{trip_id}/data/", note="他人行程地图数据（应 404）")
        checks_for_mode.append({"check": "越权取他人行程地图数据被拒", "ok": status == 404})
        status, body, _headers = alice.get(f"/maps/trips/{trip_id}/data/", note="本人行程地图数据")
        checks_for_mode.append(
            {"check": "本人行程地图数据可读且无私有凭据", "ok": status == 200 and PRIVATE_JS_CODE not in body}
        )

        # ---------- 同源代理：边界与无真实出网 ----------
        status, body, headers = bob.get("/maps/_AMapService/v3/geocode/regeo?location=1,2", note="代理（合法路径）")
        if mode == "disabled":
            checks_for_mode.append(
                {
                    "check": "未启用时代理返回 503 且不发上游请求",
                    "ok": status == 503 and "MAP_SERVICE_DISABLED" in body,
                }
            )
        else:
            # 隔离服务器已禁止真实出网：这里证明「不发真实请求」而不是「拿不到数据」
            checks_for_mode.append(
                {
                    "check": "启用时代理不发真实上游请求（隔离环境拒绝出网）",
                    "ok": status == 504 and "UPSTREAM_UNREACHABLE" in body,
                }
            )
        checks_for_mode.append(
            {"check": "代理响应不泄露私有凭据", "ok": PRIVATE_WS_KEY not in body and PRIVATE_JS_CODE not in body}
        )

        if mode == "full":
            status, body, _headers = bob.get(
                "/maps/_AMapService/v3/direction/driving?origin=1,2&destination=3,4", note="代理（未开放路径）"
            )
            checks_for_mode.append(
                {"check": "未开放的官方路径被拒（403）", "ok": status == 403 and "PATH_NOT_ALLOWED" in body}
            )
            status, body, _headers = bob.get(
                "/maps/_AMapService/v3/geocode/regeo?location=1,2&jscode=attacker",
                note="代理（客户端自带 jscode）",
            )
            checks_for_mode.append(
                {"check": "客户端自带 jscode 被拒（400）", "ok": status == 400 and "JSCode_NOT_ALLOWED" in body}
            )
            status, body, _headers = bob.get(
                "/maps/_AMapService/v3/geocode/regeo?target=http://evil.example", note="代理（不支持参数）"
            )
            checks_for_mode.append(
                {"check": "不支持的参数被拒（400）", "ok": status == 400 and "PARAM_NOT_ALLOWED" in body}
            )
        else:
            status, body, _headers = bob.get(
                "/maps/_AMapService/v3/direction/driving?origin=1,2&destination=3,4", note="代理（未开放路径）"
            )
            checks_for_mode.append(
                {
                    "check": "未启用时未开放路径同样不发请求（503）",
                    "ok": status == 503 and "MAP_SERVICE_DISABLED" in body,
                }
            )
        # POST 在 HTTP 层先被 CSRF 拒绝（403）；「只允许 GET」的 405 由单元测试覆盖
        status, body, _headers = bob.post(
            "/maps/_AMapService/v3/geocode/regeo", {"location": "1,2"}, note="代理（POST）"
        )
        checks_for_mode.append(
            {"check": "代理不接受 POST（403/405）", "ok": status in (403, 405)}
        )

        # ---------- 发布与公开页 ----------
        revision = int(re.search(r'name="expected_revision" value="(\d+)"', alice.get(page)[1]).group(1))
        alice.post_form(page, page + "conditions/", {
            "expected_revision": revision, "origin_code": "SYN-O0", "depart": "09:45", "deadline": "18:00",
            "budget_yuan": "50.00", "interest_tags": ["历史"], "rest_start": [], "rest_end": [],
        }, note="alice 确认条件")
        revision = int(re.search(r'name="expected_revision" value="(\d+)"', alice.get(page)[1]).group(1))
        alice.post_form(page, page + "draft/", {"expected_revision": revision, "order": ["SYN-A", "SYN-B"]}, note="保存草稿")

        # 草稿保存后再看工作台：顺序项应带地图联动属性，载荷应列出不可定位的合成节点
        status, workbench_after, _headers = alice.get(page, note="复查工作台（已保存草稿）")
        payload_after = payload_from_page(workbench_after)
        checks_for_mode.append(
            {
                "check": "顺序项带有地图联动属性",
                "ok": 'data-map-target="SYN-A"' in workbench_after
                and 'data-map-target="SYN-B"' in workbench_after,
            }
        )
        checks_for_mode.append(
            {
                "check": "载荷列出不可定位的合成节点（含起点）",
                "ok": payload_after is not None
                and {item["code"] for item in payload_after.get("unlocatable", [])} == {"SYN-O0", "SYN-A", "SYN-B"}
                and payload_after.get("points") == [],
            }
        )
        revision = int(re.search(r'name="expected_revision" value="(\d+)"', workbench_after).group(1))
        alice.post_form(page, page + "preview/", {
            "expected_revision": revision, "order": ["SYN-A", "SYN-B"],
        }, note="核算预览")

        preview_page = f"/share/trips/{trip_id}/publish/"
        status, html, _headers = alice.get(preview_page, note="发布预览")
        revision = int(re.search(r'name="expected_revision" value="(\d+)"', html).group(1))
        plan_id = re.search(r'name="plan_id" value="(\d+)"', html).group(1)
        status, _text, _headers = alice.post_form(preview_page, f"/share/trips/{trip_id}/publish/confirm/", {
            "expected_revision": revision, "request_key": "map-http-publish", "plan_id": plan_id,
            "title": "地图核验公开路线", "summary": "", "confirmed_field": ["fields", "review"],
        }, note="发布")
        checks_for_mode.append({"check": "发布成功(302)", "ok": alice.last_step["first_status"] == 302})

        status, listing, _headers = bob.get("/share/", note="公开列表")
        route_id = int(re.search(r"/share/routes/(\d+)/", listing).group(1))
        status, public_html, _headers = bob.get(f"/share/routes/{route_id}/", note="公开详情")
        public_payload = payload_from_page(public_html)
        checks_for_mode.append(
            {
                "check": "公开页有地图容器与联动属性",
                "ok": status == 200 and "data-map-panel" in public_html and 'data-map-target="SYN-A"' in public_html,
            }
        )
        checks_for_mode.append(
            {
                "check": "公开页地图载荷只来自公开投影且合成节点不可定位",
                "ok": public_payload is not None
                and public_payload.get("points") == []
                and {item["code"] for item in public_payload.get("unlocatable", [])} == {"SYN-A", "SYN-B"},
            }
        )
        checks_for_mode.append(
            {
                "check": "公开页不泄露私有凭据",
                "ok": PRIVATE_WS_KEY not in public_html and PRIVATE_JS_CODE not in public_html,
            }
        )

        # ---------- 复制与评论仍可用（本地业务不受地图配置影响） ----------
        status, _text, _headers = bob.post_form(
            f"/share/routes/{route_id}/", f"/share/routes/{route_id}/copy/",
            {"request_key": "map-http-copy"}, note="bob 复制",
        )
        copied_id = int(re.search(r"/share/copies/(\d+)/", bob.last_step["final"]).group(1))
        status, copy_html, _headers = bob.get(f"/share/copies/{copied_id}/", note="复制落地页")
        checks_for_mode.append({"check": "复制流程仍可用", "ok": status == 200 and "参考顺序" in copy_html})

        status, _text, _headers = bob.post_form(
            f"/share/routes/{route_id}/", f"/share/routes/{route_id}/comment/",
            {"body": "<script>alert(1)</script> 地图核验评论", "request_key": "map-http-comment"},
            note="发表评论",
        )
        status, public_html, _headers = bob.get(f"/share/routes/{route_id}/", note="复查公开详情")
        checks_for_mode.append(
            {
                "check": "评论仍转义且公开页仍可用",
                "ok": "&lt;script&gt;" in public_html and "<script>alert(1)</script>" not in public_html,
            }
        )

        # ---------- 统计页（管理员） ----------
        from_staff = Session()
        from_staff.login("alice")
        from_staff.get("/planning/stats/", note="统计页（非 staff）")
        checks_for_mode.append(
            {"check": "普通用户不能打开统计页", "ok": from_staff.last_step["first_status"] in (302, 403)}
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        log_handle.close()
        tail = log_path.read_text(encoding="utf-8", errors="replace")
        if "Traceback" in tail:
            print("--- server log tail ---")
            print(tail[-2000:])
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(db) + suffix).unlink(missing_ok=True)
            except PermissionError:
                print("临时库文件仍被占用，跳过清理:", str(db) + suffix)


def main() -> int:
    for mode in ("disabled", "full"):
        checks.append({"mode": mode, "check": "--- 地图配置模式 ---", "ok": True})
        run_mode(mode, checks)
    failures = [item for item in checks if not item["ok"]]
    report = {
        "base": BASE,
        "steps": steps,
        "checks": checks,
        "failures": failures,
        "verdict": "PASS" if not failures else "FAIL",
        "notes": [
            "真实 HTTP（urllib + cookie 会话），不是 Django 测试客户端。",
            "两种地图配置各跑一遍：disabled（未启用）与 full（假凭据 + 服务端禁止真实出网）。",
            "隔离服务器已把 maps.http.request_bytes 替换成拒绝出网，因此没有任何真实地图调用。",
            "浏览器渲染与 390px 布局由 Codex 用隔离服务器脚本另行验证。",
        ],
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"checks": len(checks), "failures": failures, "verdict": report["verdict"]},
                     ensure_ascii=False, indent=2))
    shutil.rmtree(Path(tempfile.gettempdir()) / "t5_flow", ignore_errors=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
