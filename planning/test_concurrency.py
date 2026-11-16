"""真实文件 SQLite 上的并发验证：独立连接/线程。

覆盖：两个页面同时采用、采用与进度竞争、重复请求、数据库锁失败。
要求：允许一个成功一个过期/忙碌；无未捕获 500；无重复采用；无事实丢失。
"""

from __future__ import annotations

import sqlite3
import threading

from django.db import connection
from django.test import Client, TransactionTestCase

from execution.models import TripVisit
from planning.models import IdempotencyRecord, PlanVersion, Trip
from planning.testutils import (
    PASSWORD,
    adopt,
    create_preview,
    import_catalog,
    make_users,
    ready_trip,
    report,
    save_draft,
    seed_candidates,
)


def run_parallel(calls):
    """让若干调用在同一屏障后并发执行；每个线程结束前关闭自己的连接。"""

    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)
    errors: list = [None] * len(calls)

    def runner(index: int, fn) -> None:
        try:
            barrier.wait(timeout=10)
            results[index] = fn()
        except Exception as exc:  # noqa: BLE001 - 测试需要记录任何异常
            errors[index] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=runner, args=(index, fn)) for index, fn in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results, errors


class ConcurrentBase(TransactionTestCase):
    """真实文件 SQLite（设置中的 test_db.sqlite3），不包在单事务里，线程可见。"""

    def setUp(self) -> None:
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        self.database_name = str(connection.settings_dict["NAME"])

    def make_client(self, user) -> Client:
        client = Client()
        client.force_login(user)
        return client

    def build_ready_trip(self, order: str = "SYN-A,SYN-B", **kwargs) -> Trip:
        client = self.make_client(self.alice)
        return ready_trip(client, self.alice, order=order, **kwargs)


class TwoPageAdoptTests(ConcurrentBase):
    def test_two_pages_adopting_the_same_preview(self):
        trip = self.build_ready_trip()
        preview = trip.previews.order_by("-created_at").first()
        expected = trip.revision
        clients = [self.make_client(self.alice), self.make_client(self.alice)]

        def make_call(index: int):
            def call():
                return clients[index].post(
                    f"/planning/trips/{trip.pk}/adopt/",
                    {
                        "preview_id": preview.pk,
                        "expected_revision": expected,
                        "request_key": f"page-{index}",
                    },
                )

            return call

        results, errors = run_parallel([make_call(0), make_call(1)])
        self.assertEqual(errors, [None, None], errors)
        statuses = sorted(result.status_code for result in results)
        self.assertEqual(statuses[0], 302)
        self.assertEqual(statuses[1], 409)
        self.assertNotIn(500, statuses)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind="adopted").count(), 1)
        trip.refresh_from_db()
        self.assertIsNotNone(trip.adopted_plan_id)

    def test_duplicate_adopt_requests_with_same_key_are_idempotent(self):
        trip = self.build_ready_trip()
        preview = trip.previews.order_by("-created_at").first()
        expected = trip.revision
        clients = [self.make_client(self.alice), self.make_client(self.alice)]

        def make_call(index: int):
            def call():
                return clients[index].post(
                    f"/planning/trips/{trip.pk}/adopt/",
                    {
                        "preview_id": preview.pk,
                        "expected_revision": expected,
                        "request_key": "duplicate-key",
                    },
                )

            return call

        results, errors = run_parallel([make_call(0), make_call(1)])
        self.assertEqual(errors, [None, None], errors)
        statuses = [result.status_code for result in results]
        # 同 key 同载荷：两页都不应得到 500；至少一个成功，采用记录只有一条
        self.assertNotIn(500, statuses)
        self.assertIn(302, statuses)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind="adopted").count(), 1)
        self.assertEqual(
            IdempotencyRecord.objects.filter(scope=f"adopt:{trip.pk}", key="duplicate-key").count(), 1
        )


class AdoptVersusProgressTests(ConcurrentBase):
    def test_adopt_racing_with_progress_report(self):
        trip = self.build_ready_trip(order="SYN-A")
        preview = trip.previews.order_by("-created_at").first()
        # 先开始执行，让报告与采用都合法
        from planning.testutils import adopt as adopt_fn
        from planning.testutils import start as start_fn

        setup_client = self.make_client(self.alice)
        adopt_fn(setup_client, trip, preview.pk, "setup-adopt")
        start_fn(setup_client, trip, "setup-start")
        trip.refresh_from_db()

        self.save_draft_for(trip, "SYN-A")
        create_preview(setup_client, trip, "SYN-A")
        trip.refresh_from_db()
        second_preview = trip.previews.order_by("-created_at").first()
        expected = trip.revision

        adopt_client = self.make_client(self.alice)
        report_client = self.make_client(self.alice)

        def adopt_call():
            return adopt_client.post(
                f"/planning/trips/{trip.pk}/adopt/",
                {
                    "preview_id": second_preview.pk,
                    "expected_revision": expected,
                    "request_key": "race-adopt",
                },
            )

        def report_call():
            return report_client.post(
                f"/execution/trips/{trip.pk}/report/",
                {
                    "expected_revision": expected,
                    "request_key": "race-report",
                    "current": "11:00",
                    "place_code": "SYN-A",
                    "arrive": "10:30",
                },
            )

        results, errors = run_parallel([adopt_call, report_call])
        self.assertEqual(errors, [None, None], errors)
        statuses = sorted(result.status_code for result in results)
        self.assertNotIn(500, statuses)
        # 允许一成一过期：至少一个成功，失败的那个必须是结构化拒绝
        self.assertIn(302, statuses)
        for result in results:
            self.assertIn(result.status_code, (302, 409))

        # 事实不丢：报告要么保存，要么被明确拒绝，不会既无记录又无错误
        trip.refresh_from_db()
        if TripVisit.objects.filter(trip=trip).exists():
            self.assertEqual(TripVisit.objects.filter(trip=trip).count(), 1)
        else:
            self.assertEqual(statuses.count(409), 2)

    def save_draft_for(self, trip: Trip, order: str) -> None:
        client = self.make_client(self.alice)
        save_draft(client, trip, order)


class SqliteLockTests(ConcurrentBase):
    def test_locked_database_returns_structured_busy_instead_of_500(self):
        trip = self.build_ready_trip(order="SYN-A")
        client = self.make_client(self.alice)
        trip.refresh_from_db()
        drafts_before = PlanVersion.objects.filter(trip=trip, kind="draft").count()

        # 另一个连接持有写锁；把本连接等待时间缩短，让冲突在测试时间内暴露
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=300;")
        blocker = sqlite3.connect(self.database_name, timeout=0.3)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            blocker.execute("UPDATE planning_trip SET name = name WHERE id = ?", (trip.pk,))
            response = client.post(
                f"/planning/trips/{trip.pk}/draft/",
                {"expected_revision": trip.revision, "order": "SYN-A"},
            )
        finally:
            blocker.rollback()
            blocker.close()
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA busy_timeout=20000;")

        self.assertNotEqual(response.status_code, 500)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "STORAGE_BUSY", status_code=409)
        # 锁冲突时没有半份结果
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind="draft").count(), drafts_before)

    def test_write_succeeds_after_lock_is_released(self):
        trip = self.build_ready_trip(order="SYN-A")
        client = self.make_client(self.alice)
        trip.refresh_from_db()
        drafts_before = PlanVersion.objects.filter(trip=trip, kind="draft").count()
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=300;")
        blocker = sqlite3.connect(self.database_name, timeout=0.3)
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute("UPDATE planning_trip SET name = name WHERE id = ?", (trip.pk,))
        blocked = client.post(
            f"/planning/trips/{trip.pk}/draft/",
            {"expected_revision": trip.revision, "order": "SYN-A"},
        )
        blocker.rollback()
        blocker.close()
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=20000;")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind="draft").count(), drafts_before)

        # 锁释放后同一请求重试成功，且不产生重复采用
        trip.refresh_from_db()
        retried = client.post(
            f"/planning/trips/{trip.pk}/draft/",
            {"expected_revision": trip.revision, "order": "SYN-A"},
        )
        self.assertEqual(retried.status_code, 302)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind="draft").count(), drafts_before + 1)
