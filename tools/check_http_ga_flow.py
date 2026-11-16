"""真实 HTTP 探针：通过浏览器同款表单跑一次纯 GA 并打开运行详情。

流程：注册临时用户 → 加候选 → 建行程 → 确认条件 → 工作台取 CSRF → 提交 GA 表单
→ 跟随跳转到运行详情页 → 核对中文页面与计数展示。

用法（先启动 runserver）：
    .venv\\Scripts\\python.exe tools\\check_http_ga_flow.py http://127.0.0.1:8734
"""

from __future__ import annotations

import http.cookiejar
import re
import secrets
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import os  # noqa: E402

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import User  # noqa: E402

from catalog.models import Place  # noqa: E402
from planning.models import CandidateEntry, SearchRun, Trip  # noqa: E402
from planning.services import purge_trip  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8734"
USERNAME = "ga_http_probe"
PASSWORD = secrets.token_urlsafe(10)


def token(html: str) -> str:
    match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)
    assert match, "页面里找不到 CSRF token"
    return match.group(1)


def main() -> int:
    user, _ = User.objects.get_or_create(username=USERNAME)
    user.set_password(PASSWORD)
    user.save()
    for existing in Trip.objects.filter(owner=user):
        purge_trip(existing)
    for code in ("SYN-A", "SYN-B", "SYN-C", "SYN-D"):
        CandidateEntry.objects.get_or_create(owner=user, place=Place.objects.get(code=code))

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def get(path: str):
        return opener.open(BASE + path, timeout=30)

    def post(path: str, data: dict, referer: str):
        page = get(referer).read().decode("utf-8")
        payload = dict(data)
        payload["csrfmiddlewaretoken"] = token(page)
        request = urllib.request.Request(
            BASE + path,
            data=urllib.parse.urlencode(payload, doseq=True).encode("utf-8"),
            headers={"Referer": BASE + referer, "Content-Type": "application/x-www-form-urlencoded"},
        )
        return opener.open(request, timeout=60)

    login_page = get("/accounts/login/").read().decode("utf-8")
    request = urllib.request.Request(
        BASE + "/accounts/login/",
        data=urllib.parse.urlencode(
            {"csrfmiddlewaretoken": token(login_page), "username": USERNAME, "password": PASSWORD}
        ).encode("utf-8"),
        headers={"Referer": BASE + "/accounts/login/"},
    )
    print("登录:", opener.open(request, timeout=20).getcode())

    print("建行程:", post("/planning/trips/new/", {"name": "GA HTTP 探针", "trip_date": "2026-10-24"}, "/planning/trips/").getcode())
    trip = Trip.objects.filter(owner=user).latest("pk")
    trip.refresh_from_db()

    print(
        "确认条件:",
        post(
            f"/planning/trips/{trip.pk}/conditions/",
            {
                "expected_revision": trip.revision,
                "origin_code": "SYN-O0",
                "depart": "09:45:00",
                "deadline": "18:00:00",
                "budget_yuan": "80.00",
                "interest_tags": ["历史", "自然"],
                "rest_start": [""],
                "rest_end": [""],
                "reservation_codes": ["SYN-D"],
            },
            f"/planning/trips/{trip.pk}/",
        ).getcode(),
    )

    trip.refresh_from_db()
    workbench = get(f"/planning/trips/{trip.pk}/").read().decode("utf-8")
    print("工作台含 GA 入口:", "纯 GA 生成方案" in workbench)
    print("工作台含未接入提示:", "系统内 AI 与地图尚未接入" in workbench)

    run_page = post(
        f"/planning/trips/{trip.pk}/ga-search/",
        {
            "expected_revision": trip.revision,
            "request_key": "http-ga-1",
            "source": "development",
            "seed": "20261025",
            "population": "24",
            "elites": "2",
            "tournament_size": "3",
            "crossover_rate": "0.8",
            "mutation_rate": "0.2",
            "max_generations": "10",
            "max_submissions": "400",
            "wall_clock_limit_seconds": "5",
        },
        f"/planning/trips/{trip.pk}/",
    )
    html = run_page.read().decode("utf-8")
    print("运行详情 HTTP:", run_page.getcode(), "最终地址:", run_page.geturl())
    print("详情含逐代摘要:", "逐代摘要" in html)
    print("详情含计数:", "评价提交" in html and "缓存命中" in html)
    print("详情含停止原因:", "停止原因" in html)

    run = SearchRun.objects.filter(trip=trip).first()
    print("运行记录:", run.pk, run.status, run.stop_reason, run.counts)
    print("最好路线:", run.best_order)
    print("是否自动采用:", trip.adopted_plan_id is not None)

    listing = get(f"/planning/trips/{trip.pk}/ga-runs/").read().decode("utf-8")
    print("运行列表 HTTP 200 且含记录:", "运行列表" in listing)

    # 窄屏与提示一致性：表格必须可局部滚动，CSS 必须含收缩规则
    css = get("/static/app.css").read().decode("utf-8")
    workbench = get(f"/planning/trips/{trip.pk}/").read().decode("utf-8")
    print("工作台含 table-responsive:", "table-responsive" in workbench)
    print("运行详情含 table-responsive:", "table-responsive" in html)
    print("CSS 含网格收缩规则:", "minmax(0, 1fr)" in css and "min-width: 0" in css)
    print("CSS 含输入收缩规则:", ".panel input" in css)

    # 缺预计离开时的提示一致性
    from planning import search_services as _ss

    trip.refresh_from_db()
    if trip.status == "not_started" and run.preview_id:
        opener.open(
            urllib.request.Request(
                BASE + f"/planning/trips/{trip.pk}/adopt/",
                data=urllib.parse.urlencode(
                    {
                        "csrfmiddlewaretoken": token(get(f"/planning/trips/{trip.pk}/").read().decode("utf-8")),
                        "preview_id": run.preview_id,
                        "expected_revision": trip.revision,
                        "request_key": "http-adopt",
                    }
                ).encode("utf-8"),
                headers={"Referer": BASE + f"/planning/trips/{trip.pk}/"},
            ),
            timeout=30,
        )
        trip.refresh_from_db()
        opener.open(
            urllib.request.Request(
                BASE + f"/execution/trips/{trip.pk}/start/",
                data=urllib.parse.urlencode(
                    {
                        "csrfmiddlewaretoken": token(get(f"/execution/trips/{trip.pk}/").read().decode("utf-8")),
                        "expected_revision": trip.revision,
                        "request_key": "http-start",
                    }
                ).encode("utf-8"),
                headers={"Referer": BASE + f"/execution/trips/{trip.pk}/"},
            ),
            timeout=30,
        )
        trip.refresh_from_db()
        execution_page = get(f"/execution/trips/{trip.pk}/").read().decode("utf-8")
        opener.open(
            urllib.request.Request(
                BASE + f"/execution/trips/{trip.pk}/report/",
                data=urllib.parse.urlencode(
                    {
                        "csrfmiddlewaretoken": token(execution_page),
                        "expected_revision": trip.revision,
                        "request_key": "http-report",
                        "current": "11:00",
                        "current_location_code": "SYN-A",
                        "place_code": "SYN-A",
                        "arrive": "10:00",
                        "visit_start": "10:00",
                    }
                ).encode("utf-8"),
                headers={"Referer": BASE + f"/execution/trips/{trip.pk}/"},
            ),
            timeout=30,
        )
        trip.refresh_from_db()
        second = post(
            f"/planning/trips/{trip.pk}/ga-search/",
            {
                "expected_revision": trip.revision,
                "request_key": "http-ga-2",
                "source": "development",
                "seed": "7",
                "population": "20",
                "max_generations": "5",
                "max_submissions": "200",
            },
            f"/planning/trips/{trip.pk}/",
        )
        detail = second.read().decode("utf-8")
        run2 = SearchRun.objects.filter(trip=trip).latest("pk")
        print("缺预测运行状态:", run2.status)
        print("详情含适配阻断码:", "CURRENT_ACTIVITY_NEEDS_FORECAST" in detail)
        print("详情含中文提示:", "请先报告预计离开" in detail)
        print("详情含执行状态阻断标记:", "执行状态阻断" in detail)

    ok = (
        run.status == "succeeded"
        and run.preview_id is not None
        and "逐代摘要" in html
        and "table-responsive" in workbench
        and "table-responsive" in html
        and "minmax(0, 1fr)" in css
    )
    print("结论:", "通过" if ok else "不通过")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
