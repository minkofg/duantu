"""规划侧请求日志与引用保护回归测试：请求级留痕、来源白名单、历史口径、资料/路段引用保护。

全部在临时测试库上跑，并沿用 `planning.testutils` 的屏蔽配置（不读真实 secrets、
不做真实模型/地图调用）。
"""

from __future__ import annotations

import json

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.urls import reverse

from catalog.models import Place, PlaceVersion, TransportLeg
from planning import request_log, search_services, stats_services
from planning.errors import IdempotencyConflict
from planning.models import GenerationOutcome, GenerationRequest, GenerationSource, PlanMode
from planning.testutils import PASSWORD, T2TestCase

SMALL = {"population": 16, "max_generations": 2, "max_submissions": 60, "seed": 7}


def add_new_place_version(code: str) -> PlaceVersion:
    """按最新版本派生一个新资料版本（模拟资料更新）。"""

    place = Place.objects.get(code=code)
    version = place.latest_version()
    values = {
        field.name: getattr(version, field.name)
        for field in PlaceVersion._meta.fields
        if field.name not in {"id", "created_at", "version_no"}
    }
    values.update(version_no=version.version_no + 1, ticket_cents=(version.ticket_cents or 0) + 1)
    return PlaceVersion.objects.create(**values)


class PreflightLoggingTests(T2TestCase):
    """参数预检失败也要留痕；同一请求标识重投只算一次；越权不记他人。"""

    def ga(self, trip, data, *, client=None):
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": "pf-1"}
        payload.update(SMALL)
        payload.update(data)
        return (client or self.client).post(reverse("planning:ga_search", args=[trip.pk]), payload)

    def test_invalid_population_is_logged_once(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        data = {"population": "abc"}
        for _ in range(2):
            response = self.ga(trip, data)
            self.assertEqual(response.status_code, 400)
        rows = GenerationRequest.objects.filter(trip=trip, request_key="pf-1")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().status, GenerationOutcome.INPUT_ERROR)

    def test_invalid_expected_revision_is_logged(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        response = self.ga(trip, {"expected_revision": "abc"})
        self.assertEqual(response.status_code, 400)
        row = GenerationRequest.objects.get(trip=trip, request_key="pf-1")
        self.assertEqual(row.status, GenerationOutcome.INPUT_ERROR)

    def test_ai_entry_logs_invalid_params_too(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:ai_search", args=[trip.pk]),
            {
                "expected_revision": trip.revision,
                "request_key": "pf-ai",
                "population": "abc",
                "seed": "7",
            },
        )
        self.assertEqual(response.status_code, 400)
        rows = GenerationRequest.objects.filter(trip=trip, request_key="pf-ai")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().status, GenerationOutcome.INPUT_ERROR)

    def test_same_key_other_payload_is_rejected_and_audited(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        self.assertEqual(self.ga(trip, {"population": "abc"}).status_code, 400)
        response = self.ga(trip, {"population": "12"})
        self.assertEqual(response.status_code, 409)
        row = GenerationRequest.objects.get(trip=trip, request_key="pf-1")
        # 原记录不被覆盖，拒绝留审计
        self.assertEqual(row.status, GenerationOutcome.INPUT_ERROR)
        rejected = (row.detail or {}).get("rejected_replays") or []
        self.assertTrue(rejected)
        self.assertEqual(rejected[-1]["code"], "IDEMPOTENCY_CONFLICT")

    def test_other_users_trip_is_not_logged(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        bob = Client()
        bob.force_login(self.bob)
        response = self.ga(trip, {"population": "abc"}, client=bob)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(GenerationRequest.objects.filter(owner=self.bob).exists())

    def test_anonymous_post_is_not_logged(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        guest = Client()
        response = self.ga(trip, {"population": "abc"}, client=guest)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GenerationRequest.objects.filter(trip=trip).exists())


class LegacyReplayTests(T2TestCase):
    """历史记录没有可证明的意图摘要时，不能静默接纳任何新载荷。"""

    def test_empty_digest_replay_is_rejected_and_audited(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        row = GenerationRequest.objects.create(
            owner=self.alice,
            trip=trip,
            mode=PlanMode.INITIAL,
            source=GenerationSource.MANUAL,
            status=GenerationOutcome.PASSED,
            request_key="legacy-nodigest",
            intent_digest="",
        )
        with self.assertRaises(IdempotencyConflict):
            request_log.start(
                owner=self.alice,
                trip=trip,
                mode=PlanMode.INITIAL,
                source=request_log.SOURCE_MANUAL,
                request_key="legacy-nodigest",
                intent={"action": "ga-search", "seed": 7},
            )
        row.refresh_from_db()
        # 原结果与原状态保持不变，只追加拒绝审计；没有回填假哈希
        self.assertEqual(row.status, GenerationOutcome.PASSED)
        self.assertEqual(row.intent_digest, "")
        rejected = (row.detail or {}).get("rejected_replays") or []
        self.assertEqual(rejected[-1]["code"], "UNVERIFIABLE_INTENT")
        self.assertEqual(GenerationRequest.objects.filter(request_key="legacy-nodigest").count(), 1)


class FormalRateTests(T2TestCase):
    """正式通过率的分母只含可保证完整采集的请求。"""

    def test_legacy_does_not_improve_formal_rate(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        GenerationRequest.objects.create(
            owner=self.alice, trip=trip, request_key="daily", source=GenerationSource.MANUAL,
            status=GenerationOutcome.INPUT_ERROR, intent_digest="a" * 64,
        )
        GenerationRequest.objects.create(
            owner=self.alice, trip=trip, request_key="historic", source=GenerationSource.LEGACY,
            status=GenerationOutcome.PASSED,
        )
        summary = stats_services.summarise(GenerationRequest.objects.filter(trip=trip))
        self.assertEqual(summary["formal_terminal"], 1)
        self.assertEqual(summary["pass_rate"], 0)
        self.assertEqual(summary["legacy_terminal"], 1)
        self.assertEqual(summary["legacy_passed"], 1)
        self.assertEqual(summary["legacy_pass_rate"], 1)
        self.assertIn("不并入", summary["legacy_note"])

    def test_pure_legacy_group_is_not_applicable(self):
        row = GenerationRequest.objects.create(
            owner=self.alice, request_key="only-legacy", source=GenerationSource.LEGACY,
            status=GenerationOutcome.PASSED, intent_digest="b" * 64,
        )
        summary = stats_services.summarise([row])
        self.assertIsNone(summary["pass_rate"])
        self.assertIn("不适用", summary["pass_rate_note"])
        self.assertEqual(summary["legacy_passed"], 1)


class ReferenceProtectionTests(T2TestCase):
    """只剩运行快照 / 只剩公开历史引用时，资料与路段版本仍然受保护。"""

    def _run_search(self, trip, key="ref-search"):
        params, seed = search_services.parse_params(SMALL)
        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision,
            params=params, seed=seed, request_key=key,
        )

    def test_version_kept_when_only_a_run_snapshot_references_it(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        self._run_search(trip)
        version = Place.objects.get(code="SYN-A").latest_version()
        # 清掉计划/预览/冻结这些引用，只留搜索运行（含输入快照）
        trip.plans.all().update(used_versions={}, used_legs={})
        trip.previews.all().update(used_versions={}, used_legs={})
        trip.__class__.objects.filter(pk=trip.pk).update(frozen_versions={}, frozen_legs={})
        refs = version.referenced_by()
        self.assertTrue(any("搜索运行" in item for item in refs), refs)
        with self.assertRaises(ValidationError):
            version.delete()
        self.assertTrue(PlaceVersion.objects.filter(pk=version.pk).exists())

    def test_leg_kept_when_only_a_run_snapshot_references_it(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        self._run_search(trip, key="ref-search-leg")
        trip.plans.all().update(used_versions={}, used_legs={})
        trip.previews.all().update(used_versions={}, used_legs={})
        trip.__class__.objects.filter(pk=trip.pk).update(frozen_versions={}, frozen_legs={})
        run = trip.search_runs.order_by("-id").first()
        leg_id = next(iter((run.used_legs or {}).values()))
        leg = TransportLeg.objects.get(pk=leg_id)
        self.assertTrue(any("搜索运行" in item for item in leg.referenced_by()))
        with self.assertRaises(ValidationError):
            leg.delete()
        self.assertTrue(TransportLeg.objects.filter(pk=leg.pk).exists())

    def test_version_kept_when_only_public_history_references_it(self):
        from sharing import services as sharing_services
        from sharing.models import PublicRoute

        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = sharing_services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="ref-pub",
            title="引用保护", summary="", confirmed_fields=["fields", "review"],
        )
        route = PublicRoute.objects.get(pk=result["route_id"])
        # 只改标题：新增一个不可变公开版本，历史版本仍保留
        sharing_services.update_public_route(
            user=self.alice, route=route, expected_revision=route.revision,
            request_key="ref-pub-meta", title="引用保护 v2", summary="",
        )
        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 2)
        version = Place.objects.get(code="SYN-A").latest_version()
        # 清掉计划/预览/冻结/运行这些引用，只留公开历史版本
        trip.plans.all().update(used_versions={}, used_legs={})
        trip.previews.all().update(used_versions={}, used_legs={})
        trip.search_runs.all().update(used_versions={}, used_legs={}, input_snapshot={})
        trip.__class__.objects.filter(pk=trip.pk).update(frozen_versions={}, frozen_legs={})
        refs = version.referenced_by()
        self.assertEqual(len([item for item in refs if "公开版本" in item]), 2, refs)
        with self.assertRaises(ValidationError):
            version.delete()
        self.assertTrue(PlaceVersion.objects.filter(pk=version.pk).exists())

    def test_legacy_public_version_without_basis_still_protects(self):
        from sharing import services as sharing_services
        from sharing.models import PublicRoute, PublicRouteVersion

        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = sharing_services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="ref-legacy",
            title="旧格式", summary="", confirmed_fields=["fields", "review"],
        )
        route = PublicRoute.objects.get(pk=result["route_id"])
        version_row = route.latest_version
        # 模拟旧格式：basis 里没有 used_versions，只有投影里的「编码 + 版本号」。
        # 公开版本已不可原地改写，因此这里用原始 SQL 直接改库，模拟历史遗留数据。
        with connection.cursor() as cursor:
            cursor.execute(
                "update sharing_publicrouteversion set basis = %s where id = %s",
                [json.dumps({"change": "plan"}), version_row.pk],
            )
        version_row.refresh_from_db()
        self.assertEqual(version_row.basis, {"change": "plan"})
        trip.plans.all().update(used_versions={}, used_legs={})
        trip.previews.all().update(used_versions={}, used_legs={})
        trip.__class__.objects.filter(pk=trip.pk).update(frozen_versions={}, frozen_legs={})
        version = Place.objects.get(code="SYN-A").latest_version()
        refs = version.referenced_by()
        self.assertTrue(any("公开版本" in item for item in refs), refs)
        with self.assertRaises(ValidationError):
            version.delete()

    def test_public_projection_does_not_leak_private_ids(self):
        from sharing import services as sharing_services
        from sharing.models import PublicRoute

        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = sharing_services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="ref-leak",
            title="不泄露", summary="", confirmed_fields=["fields", "review"],
        )
        route = PublicRoute.objects.get(pk=result["route_id"])
        version_row = route.latest_version
        # 依据内部保存精确 id，访客投影里不能出现
        self.assertTrue(version_row.basis["used_versions"])
        self.assertTrue(version_row.basis["used_legs"])
        blob = json.dumps(version_row.projection, ensure_ascii=False)
        self.assertNotIn("used_versions", blob)
        self.assertNotIn("used_legs", blob)
        # 投影只允许出现白名单字段，且每个景点只公开「编码 + 版本号」这类非私有信息
        from sharing.projection import PUBLIC_FIELDS

        self.assertTrue(set(version_row.projection).issubset(set(PUBLIC_FIELDS)))
        self.assertTrue(
            set(version_row.projection["stops"][0]).issubset(
                {
                    "code",
                    "name",
                    "standard_ticket_cents",
                    "version_no",
                    "source_name",
                    "source_date",
                    # 地图适配用的公共坐标信息（未知即 None，不是私有数据）
                    "latitude",
                    "longitude",
                    "coordinate_status",
                    "coordinate_source_name",
                    "coordinate_source_url",
                    "coordinate_source_date",
                    "coordinate_system",
                    "position_role",
                    "position_note",
                    "entrance_verified",
                    "synthetic",
                }
            )
        )

    def test_admin_single_and_bulk_delete_are_both_blocked(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        self._run_search(trip, key="ref-admin")
        version = Place.objects.get(code="SYN-A").latest_version()
        trip.plans.all().update(used_versions={}, used_legs={})
        trip.previews.all().update(used_versions={}, used_legs={})
        trip.__class__.objects.filter(pk=trip.pk).update(frozen_versions={}, frozen_legs={})

        admin = User.objects.create_superuser("refreviewer", password=PASSWORD)
        self.client.force_login(admin)

        single = self.client.post(
            reverse("admin:catalog_placeversion_delete", args=[version.pk]), {"post": "yes"}
        )
        self.assertIn(single.status_code, (302, 200))
        self.assertTrue(PlaceVersion.objects.filter(pk=version.pk).exists(), "admin 单删绕过了引用保护")

        bulk = self.client.post(
            reverse("admin:catalog_placeversion_changelist"),
            {"action": "delete_selected", "_selected_action": [version.pk], "post": "yes"},
        )
        self.assertIn(bulk.status_code, (302, 200))
        self.assertTrue(PlaceVersion.objects.filter(pk=version.pk).exists(), "admin 批量删绕过了引用保护")
