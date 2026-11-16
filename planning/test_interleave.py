"""R2/R4：公共资料更新与采用/开始的确定性交错，以及执行中冻结资料的剩余采用。

用真实文件 SQLite（`test_db.sqlite3`）+ `TransactionTestCase`，资料更新由**另一个线程的独立连接**
真实提交，不是同进程内的假标记。交错点选在“校验已经通过、CAS 尚未发生”之间。
"""

from __future__ import annotations

import threading
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.test import Client, TransactionTestCase

from catalog.models import CatalogState, Place, PlaceVersion
from execution import services as execution_services
from planning import services as planning_services
from planning.models import PlanKind, Trip
from planning.testutils import PASSWORD, import_catalog, make_users, seed_candidates


class InterleaveBase(TransactionTestCase):
    def setUp(self):
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        self.client = self.make_client(self.alice)

    def make_client(self, user) -> Client:
        client = Client()
        client.force_login(user)
        return client

    def ready_trip(self, order: str = "SYN-A") -> Trip:
        trip = self.client.post("/planning/trips/new/", {"name": "交错用例", "trip_date": "2026-10-24"})
        self.assertEqual(trip.status_code, 302)
        trip = Trip.objects.filter(owner=self.alice).latest("pk")
        self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            {
                "expected_revision": trip.revision,
                "origin_code": "SYN-O0",
                "depart": "09:45",
                "deadline": "18:00",
                "budget_yuan": "50.00",
                "interest_tags": ["历史"],
                "rest_start": [""],
                "rest_end": [""],
                "reservation_codes": [],
            },
        )
        trip.refresh_from_db()
        codes = [item for item in order.split(",") if item]
        self.client.post(
            f"/planning/trips/{trip.pk}/draft/", {"expected_revision": trip.revision, "order": codes}
        )
        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/preview/", {"expected_revision": trip.revision, "order": codes}
        )
        trip.refresh_from_db()
        return trip

    def latest_preview(self, trip: Trip):
        return trip.previews.order_by("-created_at").first()

    def adopt(self, trip: Trip, key: str = "adopt") -> None:
        preview = self.latest_preview(trip)
        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": key},
        )
        self.assertEqual(response.status_code, 302, getattr(response, "content", b"")[:400])
        trip.refresh_from_db()

    def _set_journal_mode(self, mode: str) -> None:
        with connections["default"].cursor() as cursor:
            cursor.execute(f"PRAGMA journal_mode={mode};")

    def update_catalog_in_other_connection(self, *, disable: str = "SYN-A", price: int | None = None) -> int:
        """在另一个线程的独立连接上真实提交一次资料更新，返回提交后的 catalog revision。"""

        outcome: dict = {}

        def worker():
            try:
                place = Place.objects.get(code=disable)
                if price is not None:
                    latest = place.latest_version()
                    PlaceVersion.objects.create(
                        place=place,
                        version_no=latest.version_no + 1,
                        ticket_status=latest.ticket_status,
                        ticket_cents=price,
                        duration_status=latest.duration_status,
                        visit_duration_seconds=latest.visit_duration_seconds,
                        window_status=latest.window_status,
                        open_windows=latest.open_windows,
                        requires_reservation=latest.requires_reservation,
                        rest_allowed=latest.rest_allowed,
                        source_name="并发维护（合成演示）",
                    )
                else:
                    place.is_enabled = False
                    place.save(update_fields=["is_enabled"])
                outcome["revision"] = CatalogState.current()
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = repr(exc)
            finally:
                connections.close_all()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertNotIn("error", outcome, outcome)
        return outcome["revision"]


class AdoptInterleaveTests(InterleaveBase):
    def test_adopt_rejects_catalog_committed_by_other_connection(self):
        """另一连接在“页面渲染之后、提交采用之前”真实提交了一次停用。"""

        trip = self.ready_trip("SYN-A")
        preview = self.latest_preview(trip)
        expected = trip.revision
        before_revision = trip.revision
        self.update_catalog_in_other_connection()  # 独立连接、真实提交

        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": expected, "request_key": "interleave-adopt"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())
        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id)
        self.assertEqual(trip.revision, before_revision, "被拒绝的采用不能留下半份写入")

    def test_adopt_is_refused_when_other_connection_commits_mid_request(self):
        """WAL 下另一连接可以在我们的事务进行中提交；此时必须 409 且不产生半份写入。

        SQLite 的快照隔离意味着：要么我们在事务内读到新资料并显式拒绝（CATALOG_UPDATED），
        要么我们的写入以 BUSY_SNAPSHOT 失败（STORAGE_BUSY）；两种都不能提交。
        """

        trip = self.ready_trip("SYN-A")
        preview = self.latest_preview(trip)
        expected = trip.revision
        before_revision = trip.revision
        original = planning_services._ensure_preview_usable
        calls = {"n": 0}
        self._set_journal_mode("WAL")
        try:

            def interleave(*args, **kwargs):
                calls["n"] += 1
                original(*args, **kwargs)
                if calls["n"] == 1:
                    self.update_catalog_in_other_connection()

            with patch.object(planning_services, "_ensure_preview_usable", side_effect=interleave):
                response = self.client.post(
                    f"/planning/trips/{trip.pk}/adopt/",
                    {"preview_id": preview.pk, "expected_revision": expected, "request_key": "mid-adopt"},
                )
        finally:
            self._set_journal_mode("DELETE")

        self.assertGreaterEqual(calls["n"], 1)
        self.assertEqual(response.status_code, 409)
        body = response.content
        self.assertTrue(
            b"CATALOG_UPDATED" in body or b"STORAGE_BUSY" in body,
            "必须给出结构化的资料变化或存储忙碌，而不是 500 或静默成功",
        )
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())
        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id)
        self.assertEqual(trip.revision, before_revision, "被拒绝的采用不能留下半份写入")

    def test_adopt_succeeds_after_recalculation_on_new_catalog(self):
        trip = self.ready_trip("SYN-A")
        self.update_catalog_in_other_connection(disable="SYN-B")  # 与本次计划无关的资料变化

        trip.refresh_from_db()
        codes = ["SYN-A"]
        self.client.post(
            f"/planning/trips/{trip.pk}/draft/", {"expected_revision": trip.revision, "order": codes}
        )
        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/preview/", {"expected_revision": trip.revision, "order": codes}
        )
        trip.refresh_from_db()
        preview = self.latest_preview(trip)
        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "after-recalc"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trip.plans.filter(kind=PlanKind.ADOPTED).count(), 1)

    def test_disabled_place_blocks_adoption_after_recalculation(self):
        trip = self.ready_trip("SYN-A")
        self.update_catalog_in_other_connection(disable="SYN-A")

        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/draft/", {"expected_revision": trip.revision, "order": ["SYN-A"]}
        )
        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/preview/", {"expected_revision": trip.revision, "order": ["SYN-A"]}
        )
        trip.refresh_from_db()
        preview = self.latest_preview(trip)
        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "disabled"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())


class StartInterleaveTests(InterleaveBase):
    def test_start_rejects_catalog_committed_by_other_connection(self):
        trip = self.ready_trip("SYN-A")
        self.adopt(trip)
        self.update_catalog_in_other_connection(disable="SYN-A")

        response = self.client.post(
            f"/execution/trips/{trip.pk}/start/",
            {"expected_revision": trip.revision, "request_key": "start-interleave"},
        )

        self.assertEqual(response.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.status, "not_started")
        self.assertEqual(trip.frozen_versions, {})
        self.assertIsNone(trip.started_at)

    def test_start_rejects_catalog_committed_after_calculation(self):
        """WAL 下另一连接在核算之后提交；开始必须被拒绝且不进入执行中。"""

        trip = self.ready_trip("SYN-A")
        self.adopt(trip)
        original = execution_services.run_calculation
        self._set_journal_mode("WAL")
        try:

            def interleave(*args, **kwargs):
                result = original(*args, **kwargs)
                self.update_catalog_in_other_connection(disable="SYN-A")
                return result

            with patch.object(execution_services, "run_calculation", side_effect=interleave):
                response = self.client.post(
                    f"/execution/trips/{trip.pk}/start/",
                    {"expected_revision": trip.revision, "request_key": "start-mid"},
                )
        finally:
            self._set_journal_mode("DELETE")

        self.assertEqual(response.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.status, "not_started")
        self.assertEqual(trip.frozen_versions, {})
        self.assertIsNone(trip.started_at)

    def test_start_rejects_when_condition_changed_after_adoption(self):
        trip = self.ready_trip("SYN-A")
        self.adopt(trip)
        self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            {
                "expected_revision": trip.revision,
                "origin_code": "SYN-O0",
                "depart": "09:45",
                "deadline": "18:00",
                "budget_yuan": "1.00",
                "interest_tags": ["历史"],
                "rest_start": [""],
                "rest_end": [""],
                "reservation_codes": [],
            },
        )
        trip.refresh_from_db()
        response = self.client.post(
            f"/execution/trips/{trip.pk}/start/",
            {"expected_revision": trip.revision, "request_key": "stale-condition"},
        )
        self.assertEqual(response.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.status, "not_started")


class FrozenRemainingTests(InterleaveBase):
    """R4：执行中冻结资料的剩余采用不能被永久阻断。"""

    def started_trip(self) -> Trip:
        trip = self.ready_trip("SYN-A,SYN-B")
        self.adopt(trip)
        response = self.client.post(
            f"/execution/trips/{trip.pk}/start/",
            {"expected_revision": trip.revision, "request_key": "start"},
        )
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        return trip

    def report(self, trip: Trip, key: str, **fields):
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": key}
        payload.update(fields)
        return self.client.post(f"/execution/trips/{trip.pk}/report/", payload)

    def test_frozen_remaining_can_be_adopted_after_price_update(self):
        trip = self.started_trip()
        self.report(
            trip,
            "complete-a",
            current="12:00",
            place_code="SYN-A",
            arrive="10:00",
            visit_start="10:00",
            leave="12:00",
            result="completed",
        )
        self.update_catalog_in_other_connection(disable="SYN-A", price=4000)

        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/draft/", {"expected_revision": trip.revision, "order": ["SYN-B"]}
        )
        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/preview/", {"expected_revision": trip.revision, "order": ["SYN-B"]}
        )
        trip.refresh_from_db()
        preview = self.latest_preview(trip)
        self.assertTrue(preview.result_snapshot["formally_passed"], preview.result_snapshot["conflicts"])
        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "remaining-adopt"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trip.plans.filter(kind=PlanKind.ADOPTED).count(), 2)

    def test_frozen_versions_survive_admin_update(self):
        trip = self.started_trip()
        frozen = dict(trip.frozen_versions)
        self.update_catalog_in_other_connection(disable="SYN-A", price=4000)
        trip.refresh_from_db()
        self.assertEqual(trip.frozen_versions, frozen)
        page = self.client.get(f"/execution/trips/{trip.pk}/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("30.00 元", html)
        self.assertNotIn("40.00 元", html)


class AdminAndPrivateSeparationTests(InterleaveBase):
    def test_private_models_are_not_registered_in_admin(self):
        from django.contrib import admin

        from execution.models import TripVisit
        from planning.models import Trip

        self.assertFalse(admin.site.is_registered(Trip))
        self.assertFalse(admin.site.is_registered(TripVisit))

    def test_staff_admin_through_normal_entry_only_touches_own_trips(self):
        admin_user = User.objects.create_superuser("root", password=PASSWORD)
        trip = self.ready_trip("SYN-A")
        client = self.make_client(admin_user)
        page = client.get(f"/planning/trips/{trip.pk}/")
        self.assertEqual(page.status_code, 404)
