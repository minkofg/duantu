"""T2 测试公用工具：通过 Django HTTP 入口构造行程，不直接调用内部方法。"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from catalog.models import Place
from planning.models import AssistantDraft, CandidateEntry, Trip

#: 测试环境**明确屏蔽**真实服务端配置：绝不读取 secrets/ 里的真实 Key，也不读环境里的真实配置。
#: 真实连通验证一律在编排侧单独进行，测试与探针只用人工配置与人工响应。
os.environ["DEEPSEEK_CONFIG_PATH"] = str(Path(__file__).with_name("NO-REAL-CONFIG-FOR-TESTS.json"))
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ.pop("DEEPSEEK_PRICE_JSON", None)

CANDIDATE_CODES = ("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E")
PASSWORD = "Passw0rd!2026"


def assistant_draft_for(client):
    return AssistantDraft.objects.get(session_id=client.session.session_key, slot=0)


def import_catalog() -> None:
    call_command("import_synthetic_catalog", verbosity=0)


def make_users() -> tuple[User, User]:
    return (
        User.objects.create_user("alice", password=PASSWORD),
        User.objects.create_user("bob", password=PASSWORD),
    )


def seed_candidates(user: User, must_visit: tuple[str, ...] = ("SYN-A",)) -> None:
    for code in CANDIDATE_CODES:
        entry, _ = CandidateEntry.objects.get_or_create(owner=user, place=Place.objects.get(code=code))
        entry.is_must_visit = code in must_visit
        entry.save(update_fields=["is_must_visit"])


# --------------------------------------------------------------------------- #
# 自由函数：任何 Django test client 都可复用（含 TransactionTestCase 的线程内 client）
# --------------------------------------------------------------------------- #


def create_trip(client, user, name: str = "五景点合成演示", trip_date: str = "2026-10-24") -> Trip:
    response = client.post(reverse("planning:trip_create"), {"name": name, "trip_date": trip_date})
    assert response.status_code == 302, response.status_code
    return Trip.objects.filter(owner=user).latest("pk")


def confirm(
    client,
    trip: Trip,
    *,
    origin: str = "SYN-O0",
    depart: str = "09:45",
    deadline: str = "18:00",
    budget: str = "50.00",
    tags: tuple[str, ...] = ("历史", "自然"),
    rests: tuple[tuple[str, str], ...] = (("12:00", "13:00"),),
    reservations: tuple[str, ...] = (),
):
    trip.refresh_from_db()
    data = {
        "expected_revision": trip.revision,
        "origin_code": origin,
        "depart": depart,
        "deadline": deadline,
        "budget_yuan": budget,
        "interest_tags": list(tags),
        "rest_start": [item[0] for item in rests],
        "rest_end": [item[1] for item in rests],
        "reservation_codes": list(reservations),
    }
    return client.post(reverse("planning:confirm_conditions", args=[trip.pk]), data)


def save_draft(client, trip: Trip, order: str):
    trip.refresh_from_db()
    return client.post(
        reverse("planning:save_draft", args=[trip.pk]),
        {"expected_revision": trip.revision, "order": _order_list(order)},
    )


def _order_list(order: str) -> list[str]:
    """顺序表单是「一组下拉框」，提交的是列表；这里把逗号串转成列表。"""

    return [item.strip() for item in str(order or "").split(",") if item.strip()]


def create_preview(client, trip: Trip, order: str | None = None):
    trip.refresh_from_db()
    data = {"expected_revision": trip.revision}
    if order is not None:
        data["order"] = _order_list(order)
    return client.post(reverse("planning:create_preview", args=[trip.pk]), data)


def adopt(client, trip: Trip, preview_id: int, request_key: str):
    trip.refresh_from_db()
    return client.post(
        reverse("planning:adopt", args=[trip.pk]),
        {"preview_id": preview_id, "expected_revision": trip.revision, "request_key": request_key},
    )


def start(client, trip: Trip, request_key: str = "key-start-1"):
    trip.refresh_from_db()
    return client.post(
        reverse("execution:start", args=[trip.pk]),
        {"expected_revision": trip.revision, "request_key": request_key},
    )


def report(client, trip: Trip, request_key: str, **fields):
    trip.refresh_from_db()
    data = {"expected_revision": trip.revision, "request_key": request_key}
    data.update(fields)
    return client.post(reverse("execution:report", args=[trip.pk]), data)


def ready_trip(client, user, order: str = "SYN-A,SYN-B", **confirm_kwargs) -> Trip:
    trip = create_trip(client, user)
    confirm(client, trip, **confirm_kwargs)
    save_draft(client, trip, order)
    create_preview(client, trip, order)
    trip.refresh_from_db()
    return trip


class T2TestCase(TestCase):
    """普通（事务回滚）测试基类；方法委托给上面的自由函数。"""

    @classmethod
    def setUpTestData(cls) -> None:
        import_catalog()
        cls.alice, cls.bob = make_users()
        seed_candidates(cls.alice)
        seed_candidates(cls.bob)

    def setUp(self) -> None:
        self.client.force_login(self.alice)

    def create_trip(self, name: str = "五景点合成演示", trip_date: str = "2026-10-24") -> Trip:
        return create_trip(self.client, self.alice, name, trip_date)

    def confirm(self, trip: Trip, **kwargs):
        return confirm(self.client, trip, **kwargs)

    def save_draft(self, trip: Trip, order: str):
        return save_draft(self.client, trip, order)

    def create_preview(self, trip: Trip, order: str | None = None):
        return create_preview(self.client, trip, order)

    def latest_preview(self, trip: Trip):
        trip.refresh_from_db()
        return trip.previews.order_by("-created_at").first()

    def adopt(self, trip: Trip, preview_id: int, request_key: str = "key-adopt-1"):
        return adopt(self.client, trip, preview_id, request_key)

    def start(self, trip: Trip, request_key: str = "key-start-1"):
        return start(self.client, trip, request_key)

    def report(self, trip: Trip, request_key: str = "key-report-1", **fields):
        return report(self.client, trip, request_key, **fields)

    def correct(self, trip: Trip, request_key: str = "key-correct-1", **fields):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": request_key}
        data.update(fields)
        return self.client.post(reverse("execution:correct", args=[trip.pk]), data)

    def finish(self, trip: Trip, request_key: str = "key-finish-1"):
        trip.refresh_from_db()
        return self.client.post(
            reverse("execution:finish", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": request_key},
        )

    def ready_trip(self, order: str = "SYN-A,SYN-B", **confirm_kwargs) -> Trip:
        return ready_trip(self.client, self.alice, order=order, **confirm_kwargs)

    def adopted_started_trip(self, order: str = "SYN-A,SYN-B", **confirm_kwargs) -> Trip:
        trip = self.ready_trip(order=order, **confirm_kwargs)
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk)
        self.start(trip)
        trip.refresh_from_db()
        return trip
