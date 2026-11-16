"""临时探针：用真实 HTTP 复现“只改预算重新提交”的浏览器路径（R8）。

流程：注册 → 加候选 → 建行程 → 确认条件（一段休息）→ 再打开工作台按浏览器方式
原样回填并只改预算重新提交。检查两件事：第二段休息槽是空的、提交不再报重叠。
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
from planning.models import CandidateEntry, Trip  # noqa: E402
from planning.services import purge_trip  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8733"
USERNAME = "http_probe"
PASSWORD = secrets.token_urlsafe(10)

user, _ = User.objects.get_or_create(username=USERNAME)
user.set_password(PASSWORD)
user.save()
for existing in Trip.objects.filter(owner=user):
    purge_trip(existing)
for code in ("SYN-A", "SYN-B", "SYN-D"):
    CandidateEntry.objects.get_or_create(owner=user, place=Place.objects.get(code=code))

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def get(path: str):
    return opener.open(BASE + path, timeout=20)


def token(html: str) -> str:
    match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)
    assert match, "页面里找不到 CSRF token"
    return match.group(1)


def post(path: str, data: dict, referer: str):
    page = get(referer).read().decode("utf-8")
    data = dict(data)
    data["csrfmiddlewaretoken"] = token(page)
    request = urllib.request.Request(
        BASE + path,
        data=urllib.parse.urlencode(data, doseq=True).encode("utf-8"),
        headers={"Referer": BASE + referer, "Content-Type": "application/x-www-form-urlencoded"},
    )
    return opener.open(request, timeout=20)


def status_of(response) -> int:
    return response.getcode()


def main() -> int:
    login_page = get("/accounts/login/").read().decode("utf-8")
    request = urllib.request.Request(
        BASE + "/accounts/login/",
        data=urllib.parse.urlencode(
            {"csrfmiddlewaretoken": token(login_page), "username": USERNAME, "password": PASSWORD}
        ).encode("utf-8"),
        headers={"Referer": BASE + "/accounts/login/"},
    )
    print("登录:", status_of(opener.open(request, timeout=20)))

    create = post("/planning/trips/new/", {"name": "HTTP 回填探针", "trip_date": "2026-10-24"}, "/planning/trips/")
    print("建行程:", status_of(create))
    trip = Trip.objects.filter(owner=user).latest("pk")
    trip.refresh_from_db()

    first = post(
        f"/planning/trips/{trip.pk}/conditions/",
        {
            "expected_revision": trip.revision,
            "origin_code": "SYN-O0",
            "depart": "09:45:00",
            "deadline": "18:00:00",
            "budget_yuan": "50.00",
            "interest_tags": ["历史"],
            "rest_start": ["12:00:00"],
            "rest_end": ["13:00:00"],
            "reservation_codes": [],
        },
        f"/planning/trips/{trip.pk}/",
    )
    print("确认条件:", status_of(first))

    trip.refresh_from_db()
    html = get(f"/planning/trips/{trip.pk}/").read().decode("utf-8")
    starts = re.findall(r'name="rest_start" value="([^"]*)"', html)
    ends = re.findall(r'name="rest_end" value="([^"]*)"', html)
    print("工作台休息槽 rest_start:", starts)
    print("工作台休息槽 rest_end  :", ends)
    filled = [value for value in starts if value]
    print("已回填的休息段数:", len(filled), "（应为 1，说明没有把第一段复制到第二槽）")

    # 按浏览器方式：原样回填所有槽，只把预算改成 60
    second = post(
        f"/planning/trips/{trip.pk}/conditions/",
        {
            "expected_revision": trip.revision,
            "origin_code": "SYN-O0",
            "depart": "09:45:00",
            "deadline": "18:00:00",
            "budget_yuan": "60.00",
            "interest_tags": ["历史"],
            "rest_start": starts,
            "rest_end": ends,
            "reservation_codes": [],
        },
        f"/planning/trips/{trip.pk}/",
    )
    print("只改预算重新提交:", status_of(second))
    trip.refresh_from_db()
    print("新条件版本:", trip.current_condition.version_no, "预算:", trip.current_condition.budget_cents,
          "休息段数:", len(trip.current_condition.rest_intervals))

    # R9：/planning/trips/new/ 是 POST 创建端点，创建表单在 /planning/trips/
    try:
        get("/planning/trips/new/")
        print("GET /planning/trips/new/ 未按预期拒绝")
        return 1
    except urllib.error.HTTPError as exc:
        print("GET /planning/trips/new/ →", exc.code, "（创建表单在 /planning/trips/）")

    ok = len(filled) == 1 and status_of(second) == 200
    print("结论:", "通过" if ok else "不通过")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
