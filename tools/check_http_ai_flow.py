"""真实 HTTP 探针：确认无 Key 时工作台与批次页的可见状态（不联网、不调用模型）。

用法（先启动 runserver）：
    .venv\\Scripts\\python.exe tools/check_http_ai_flow.py http://127.0.0.1:8737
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
from planning.models import AiBatch, CandidateEntry, Trip  # noqa: E402
from planning.services import purge_trip  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8737"
USERNAME = "ai_http_probe"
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
    for code in ("SYN-A", "SYN-B"):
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

    print("建行程:", post("/planning/trips/new/", {"name": "AI HTTP 探针", "trip_date": "2026-10-24"}, "/planning/trips/").getcode())
    trip = Trip.objects.filter(owner=user).latest("pk")
    trip.refresh_from_db()
    post(
        f"/planning/trips/{trip.pk}/conditions/",
        {
            "expected_revision": trip.revision,
            "origin_code": "SYN-O0",
            "depart": "09:45:00",
            "deadline": "18:00:00",
            "budget_yuan": "80.00",
            "interest_tags": ["历史"],
            "rest_start": [""],
            "rest_end": [""],
            "reservation_codes": [],
        },
        f"/planning/trips/{trip.pk}/",
    )

    trip.refresh_from_db()
    workbench = get(f"/planning/trips/{trip.pk}/").read().decode("utf-8")
    print("工作台含 AI 区块:", "系统内 DeepSeek" in workbench)
    print("工作台显示当前不可用:", "当前不可用" in workbench)
    print("工作台含无 Key 说明:", "未配置系统专用 Key" in workbench)
    print("工作台含不影响纯 GA 说明:", "不影响纯 GA" in workbench)
    print("工作台含 AI 生成入口:", "AI 辅助生成方案" in workbench)
    print("工作台含独立建议入口:", "独立建议" in workbench)
    print("工作台含纯 GA 入口:", "运行纯 GA" in workbench)
    print("地图仍未接入:", "地图功能尚未开放" in workbench)

    # 无 Key 提交 AI 生成：应退化而不是 500
    trip.refresh_from_db()
    batch_page = post(
        f"/planning/trips/{trip.pk}/ai/search/",
        {
            "expected_revision": trip.revision,
            "request_key": "http-ai-1",
            "source": "development",
            "seed": "20261025",
            "population": "16",
            "max_generations": "6",
            "max_submissions": "200",
        },
        f"/planning/trips/{trip.pk}/",
    )
    html = batch_page.read().decode("utf-8")
    print("批次详情 HTTP:", batch_page.getcode())
    print("详情含退化说明:", "退化说明" in html)
    print("详情含调用留痕区块:", "调用留痕" in html)
    batch = AiBatch.objects.filter(trip=trip).latest("pk")
    print("批次状态:", batch.status, "调用数:", batch.calls.count(), "GA 运行:", batch.search_run_id)
    print("无 Key 时模型调用为 0:", batch.calls.count() == 0)

    ok = (
        "系统内 DeepSeek" in workbench
        and "当前不可用" in workbench
        and "不影响纯 GA" in workbench
        and "地图功能尚未开放" in workbench
        and batch.calls.count() == 0
        and batch.search_run_id is not None
    )
    print("结论:", "通过" if ok else "不通过")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
