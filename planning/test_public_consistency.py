"""公开版本一致性的真实并发验证（独立连接/线程，真实文件 SQLite）。

覆盖两项审查修正：
1. 公开计划更新的**提交点**必须与并发的条件写入可线性化：准备期间另一个真实 HTTP
   请求改了自己的确认条件，则更新被拒绝、**不产生**新的公开版本、不污染旧版本；
2. 公开版本一经创建即不可原地改写（模型 save / 批量 update 都拒绝）。
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from django.core.exceptions import ValidationError

from planning.errors import DomainError
from planning.test_concurrency import ConcurrentBase, run_parallel
from planning.testutils import confirm
from sharing import services as sharing_services
from sharing.models import PublicRoute, PublicRouteVersion


class PublishedMixin:
    def published(self) -> tuple[object, PublicRoute]:
        trip = self.build_ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = sharing_services.publish_route(
            user=self.alice,
            trip=trip,
            expected_revision=trip.revision,
            request_key="consistency-publish",
            title="初始公开标题",
            summary="",
            confirmed_fields=["fields", "review"],
        )
        return trip, PublicRoute.objects.get(pk=result["route_id"])


class PublicVersionConsistencyTests(PublishedMixin, ConcurrentBase):
    def test_condition_change_during_review_cannot_update_public_plan(self):
        trip, route = self.published()
        expected = route.revision
        gate = threading.Event()
        real_calculate = sharing_services.run_calculation
        holder: dict = {}

        def slow_calculate(*args, **kwargs):
            # 核算仍在**事务外**（不放长事务）；这里只是让并发写入有机会在 prepare 与
            # action 之间提交，模拟真实的两请求竞争。
            outcome = real_calculate(*args, **kwargs)
            gate.set()
            time.sleep(1.0)
            return outcome

        updater_client = self.make_client(self.alice)

        def update_call():
            with patch.object(sharing_services, "run_calculation", side_effect=slow_calculate):
                try:
                    sharing_services.update_public_route(
                        user=self.alice,
                        route=route,
                        expected_revision=expected,
                        request_key="race-plan-update",
                        title="不应更新",
                        confirmed_fields=["plan", "fields", "review"],
                    )
                    return "ok"
                except DomainError as exc:
                    holder["code"] = exc.code
                    return exc.code

        def confirm_call():
            gate.wait(timeout=15)
            trip.refresh_from_db()
            return confirm(updater_client, trip, budget="60.00", rests=()).status_code

        results, errors = run_parallel([update_call, confirm_call])
        self.assertEqual(errors, [None, None], errors)
        self.assertEqual(results[1], 302, "并发条件确认没有成功，用例前提不成立")
        self.assertNotEqual(results[0], "ok", "准备期间条件已变化，更新却成功了")

        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 1, "被拒绝的更新产生了新的公开版本")
        self.assertEqual(route.title, "初始公开标题")
        self.assertEqual(route.revision, 1)
        # 并发确认本身是有效写入，条件版本应当存在
        trip.refresh_from_db()
        self.assertEqual(trip.conditions.count(), 2)

    def test_publish_basis_is_locked_at_submit_time(self):
        """发布路径同样在提交点复查：准备之后条件变化则拒绝且不生成公开副本。"""

        trip = self.build_ready_trip(order="SYN-A,SYN-B", rests=())
        expected = trip.revision
        gate = threading.Event()
        real_calculate = sharing_services.run_calculation

        def slow_calculate(*args, **kwargs):
            outcome = real_calculate(*args, **kwargs)
            gate.set()
            time.sleep(1.0)
            return outcome

        confirmer = self.make_client(self.alice)

        def publish_call():
            with patch.object(sharing_services, "run_calculation", side_effect=slow_calculate):
                try:
                    sharing_services.publish_route(
                        user=self.alice,
                        trip=trip,
                        expected_revision=expected,
                        request_key="race-publish",
                        title="不应发布",
                        summary="",
                        confirmed_fields=["fields", "review"],
                    )
                    return "ok"
                except DomainError as exc:
                    return exc.code

        def confirm_call():
            gate.wait(timeout=15)
            trip.refresh_from_db()
            return confirm(confirmer, trip, budget="60.00", rests=()).status_code

        results, errors = run_parallel([publish_call, confirm_call])
        self.assertEqual(errors, [None, None], errors)
        self.assertEqual(results[1], 302)
        self.assertNotEqual(results[0], "ok", "准备期间条件已变化，发布却成功了")
        self.assertFalse(PublicRoute.objects.filter(source_trip=trip).exists())

    def test_two_concurrent_metadata_updates_do_not_double_bump(self):
        _trip, route = self.published()
        expected = route.revision

        def make_call(index: int):
            def call():
                try:
                    sharing_services.update_public_route(
                        user=self.alice,
                        route=route,
                        expected_revision=expected,
                        request_key=f"race-meta-{index}",
                        title=f"并发标题{index}",
                        summary="",
                    )
                    return "ok"
                except DomainError as exc:
                    return exc.code

            return call

        results, errors = run_parallel([make_call(0), make_call(1)])
        self.assertEqual(errors, [None, None], errors)
        self.assertEqual(results.count("ok"), 1, results)
        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 2, "并发元数据更新产生了多余的公开版本")
        self.assertEqual(route.revision, 2)


class PublicVersionImmutabilityTests(PublishedMixin, ConcurrentBase):
    def test_historical_version_cannot_be_overwritten(self):
        _trip, route = self.published()
        version = route.latest_version
        version.projection = {**version.projection, "title": "不应原地改写"}
        with self.assertRaises(ValidationError):
            version.save()
        version.refresh_from_db()
        self.assertEqual(version.projection["title"], "初始公开标题")

    def test_queryset_update_and_delete_are_rejected(self):
        _trip, route = self.published()
        version = route.latest_version
        with self.assertRaises(ValidationError):
            PublicRouteVersion.objects.filter(pk=version.pk).update(basis={"tampered": True})
        with self.assertRaises(ValidationError):
            PublicRouteVersion.objects.filter(pk=version.pk).delete()
        self.assertTrue(PublicRouteVersion.objects.filter(pk=version.pk).exists())

    def test_admin_cannot_change_or_delete_public_versions(self):
        from django.contrib.admin.sites import site

        from sharing.admin import PublicRouteVersionAdmin

        admin_instance = PublicRouteVersionAdmin(PublicRouteVersion, site)
        self.assertFalse(admin_instance.has_change_permission(request=None))
        self.assertFalse(admin_instance.has_delete_permission(request=None))
        self.assertFalse(admin_instance.has_add_permission(request=None))
