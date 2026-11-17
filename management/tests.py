"""/manage/ 轻量化管理门户底座、权限、导航与入口切换测试。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from catalog.models import CatalogDataset, Place, PlaceKind
from maps.config import AmapConfig
from planning.models import (
    AiBudget,
    AiLedger,
    AiLedgerStatus,
    GenerationOutcome,
    GenerationRequest,
    GenerationSource,
    IdempotencyRecord,
    MICROS_PER_CENT,
)
from sharing.models import CommentStatus, PublicRoute, PublicRouteComment, PublicStatus

PORTAL_SECTIONS = (
    ("management:overview", "/manage/", "总览"),
    ("management:places", "/manage/places/", "景点管理"),
    ("management:moderation", "/manage/moderation/", "内容审核"),
    ("management:stats", "/manage/stats/", "运行统计"),
    ("management:experiments", "/manage/experiments/", "算法对比"),
    ("management:users", "/manage/users/", "用户管理"),
)

PLACEHOLDER_SECTIONS = PORTAL_SECTIONS[1:]


class ManagePortalBaseTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user("portal-normal", password="Passw0rd!2026")
        self.inactive_staff = User.objects.create_user(
            "portal-inactive-staff", password="Passw0rd!2026", is_staff=True, is_active=False
        )
        self.staff = User.objects.create_user("portal-staff", password="Passw0rd!2026", is_staff=True)

    def test_all_manage_routes_reject_anonymous_non_staff_and_inactive_staff(self):
        for route_name, expected_path, _label in PORTAL_SECTIONS:
            url = reverse(route_name)
            self.assertEqual(url, expected_path)

            with self.subTest(actor="anonymous", route=route_name):
                self.client.logout()
                response = self.client.get(url)
                self.assertIn(response.status_code, (302, 403))
                if response.status_code == 302:
                    self.assertIn(reverse("admin:login"), response["Location"])

            with self.subTest(actor="normal_user", route=route_name):
                self.client.force_login(self.user)
                response = self.client.get(url)
                self.assertIn(response.status_code, (302, 403))
                if response.status_code == 302:
                    self.assertIn(reverse("admin:login"), response["Location"])

            with self.subTest(actor="inactive_staff", route=route_name):
                self.client.force_login(self.inactive_staff)
                response = self.client.get(url)
                self.assertIn(response.status_code, (302, 403))

    def test_staff_can_open_every_portal_shell_with_nav_fallback_and_empty_state(self):
        self.client.force_login(self.staff)
        admin_index = reverse("admin:index")
        for route_name, _expected_path, label in PORTAL_SECTIONS:
            url = reverse(route_name)
            with self.subTest(route=route_name):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                self.assertIn("manage-header", body)
                self.assertIn("manage-footer", body)
                self.assertIn("底层审计与数据底表", body)
                self.assertIn(f'href="{admin_index}"', body)
                self.assertIn(f'href="{url}" aria-current="page"', body)
                for nav_route, _nav_path, nav_label in PORTAL_SECTIONS:
                    nav_url = reverse(nav_route)
                    self.assertIn(f'href="{nav_url}"', body)
                    self.assertIn(nav_label, body)
                self.assertIn(label, body)
                if route_name == "management:overview":
                    self.assertIn("日常运营概览", body)
                else:
                    self.assertIn("manage-empty-card", body)

    def test_account_menu_links_staff_to_manage_portal_and_hides_from_normal_user(self):
        self.client.force_login(self.staff)
        staff_home = self.client.get(reverse("home"))
        self.assertEqual(staff_home.status_code, 200)
        staff_body = staff_home.content.decode("utf-8")
        manage_url = reverse("management:overview")
        self.assertIn(f'href="{manage_url}"', staff_body)
        self.assertIn("管理后台", staff_body)
        self.assertNotIn(f'href="{reverse("admin:index")}"', staff_body)

        self.client.force_login(self.user)
        user_home = self.client.get(reverse("home"))
        self.assertEqual(user_home.status_code, 200)
        self.assertNotIn("管理后台", user_home.content.decode("utf-8"))


class ManageOverviewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user("overview-normal", password="Passw0rd!2026")
        self.staff = User.objects.create_user("overview-staff", password="Passw0rd!2026", is_staff=True)
        self.url = reverse("management:overview")

    def test_empty_database_zero_denominator_and_no_secret_leak(self):
        self.client.force_login(self.staff)
        fake_amap = AmapConfig(
            js_api_key="SECRET-AMAP-JS-KEY",
            js_security_code="SECRET-AMAP-SEC-CODE",
            web_service_key="SECRET-AMAP-WEB-KEY",
            map_enabled=True,
        )
        with (
            patch("maps.config.load_config", return_value=fake_amap),
            patch.dict(
                os.environ,
                {"DEEPSEEK_API_KEY": "SECRET-DS-API-KEY", "DEEPSEEK_MODEL": "deepseek-flash"},
                clear=False,
            ),
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn("在线", body)
        self.assertIn("deepseek-flash", body)
        self.assertIn("剩余 ¥10.00 / ¥10.00", body)
        self.assertIn("¥0.00", body)
        self.assertIn("不适用", body)
        self.assertNotIn("0.0%", body)
        for secret in (
            "SECRET-AMAP-JS-KEY",
            "SECRET-AMAP-SEC-CODE",
            "SECRET-AMAP-WEB-KEY",
            "SECRET-DS-API-KEY",
        ):
            self.assertNotIn(secret, body)

        offline_amap = AmapConfig(map_enabled=False)
        with patch("maps.config.load_config", return_value=offline_amap):
            offline_resp = self.client.get(self.url)
        self.assertEqual(offline_resp.status_code, 200)
        self.assertIn("离线", offline_resp.content.decode("utf-8"))

    def test_overview_counts_accuracy_and_quick_entries(self):
        dataset = CatalogDataset.objects.create(key="REAL-TEST", title="真实测试数据集", is_synthetic=False, planning_ready=True)
        Place.objects.create(code="REAL-A1", name="岳麓山", kind=PlaceKind.ATTRACTION, is_synthetic=False, is_enabled=True, dataset=dataset)
        Place.objects.create(code="REAL-A2", name="橘子洲", kind=PlaceKind.ATTRACTION, is_synthetic=False, is_enabled=False, dataset=dataset)
        Place.objects.create(code="REAL-O1", name="五一广场", kind=PlaceKind.ORIGIN, is_synthetic=False, is_enabled=True, dataset=dataset)
        Place.objects.create(code="SYN-A1", name="合成夹具景点", kind=PlaceKind.ATTRACTION, is_synthetic=True, is_enabled=True)

        r1 = PublicRoute.objects.create(owner=self.user, title="公开路线一", status=PublicStatus.PUBLISHED)
        PublicRoute.objects.create(owner=self.user, title="公开路线二", status=PublicStatus.PUBLISHED)
        PublicRoute.objects.create(owner=self.user, title="下架路线", status=PublicStatus.HIDDEN)
        PublicRouteComment.objects.create(public_route=r1, author=self.user, body="好评", status=CommentStatus.VISIBLE)
        PublicRouteComment.objects.create(public_route=r1, author=self.user, body="隐藏评论", status=CommentStatus.HIDDEN)

        GenerationRequest.objects.create(
            owner=self.user, request_key="req-1", source=GenerationSource.MANUAL, status=GenerationOutcome.PASSED
        )
        GenerationRequest.objects.create(
            owner=self.user, request_key="req-2", source=GenerationSource.MANUAL, status=GenerationOutcome.PASSED
        )
        GenerationRequest.objects.create(
            owner=self.user, request_key="req-3", source=GenerationSource.MANUAL, status=GenerationOutcome.NO_FEASIBLE
        )
        GenerationRequest.objects.create(
            owner=self.user, request_key="req-legacy", source=GenerationSource.LEGACY, status=GenerationOutcome.CONSTRAINT_FAILED
        )
        IdempotencyRecord.objects.create(
            owner=self.user, scope="multiday-metrics", key="md-1", payload_hash="h", response_json={"status": "passed"}
        )

        AiBudget.current()
        AiBudget.objects.filter(pk=1).update(budget_micros=10_000_000, spent_micros=2_395_480, reserved_micros=0)
        AiLedger.objects.create(call_uid="c1", stage="assistant-tools", status=AiLedgerStatus.SETTLED, settled_micros=1_000_000, cost_basis="estimate")
        AiLedger.objects.create(call_uid="c2", stage="candidate", status=AiLedgerStatus.SETTLED, settled_micros=1_395_480, cost_basis="estimate")

        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual(ctx["cards"]["places"]["attractions_total"], 2)
        self.assertEqual(ctx["cards"]["places"]["attractions_enabled"], 1)
        self.assertEqual(ctx["cards"]["places"]["origins_total"], 1)
        self.assertEqual(ctx["cards"]["sharing"]["routes_published"], 2)
        self.assertEqual(ctx["cards"]["sharing"]["routes_total"], 3)
        self.assertEqual(ctx["cards"]["sharing"]["comments_visible"], 1)
        self.assertEqual(ctx["cards"]["sharing"]["comments_total"], 2)
        self.assertEqual(ctx["cards"]["planning"]["total"], 4)
        self.assertEqual(ctx["cards"]["planning"]["formal_terminal"], 3)
        self.assertEqual(ctx["cards"]["planning"]["passed"], 2)
        self.assertEqual(ctx["cards"]["planning"]["pass_rate_display"], "66.7%")
        self.assertEqual(ctx["cards"]["multiday"]["total"], 1)
        self.assertEqual(ctx["cards"]["ai_spend"]["spent_yuan"], "2.40")
        self.assertEqual(ctx["cards"]["ai_spend"]["settled_calls"], 2)

        body = response.content.decode("utf-8")
        self.assertIn("剩余 ¥7.60 / ¥10.00", body)
        self.assertIn("66.7%", body)
        self.assertIn("¥2.40", body)
        # 主视图不直接平铺微元账目（仅折叠详情中按需可见）
        import re
        visible_only = re.sub(r"<details\b.*?</details>", " ", body, flags=re.S | re.I)
        self.assertNotIn("微元", visible_only)

        for route_name in ("management:places", "management:moderation", "management:stats", "management:experiments", "management:users"):
            self.assertIn(f'href="{reverse(route_name)}"', body)

    def test_budget_update_and_reset_validation_boundaries(self):
        AiBudget.current()
        AiBudget.objects.filter(pk=1).update(budget_micros=10_000_000, spent_micros=2_400_000, reserved_micros=100_000)

        # 普通用户 POST 必须被拦截且不改预算
        self.client.force_login(self.user)
        denied = self.client.post(self.url, {"action": "update", "budget_yuan": "50.00"})
        self.assertIn(denied.status_code, (302, 403))
        self.assertEqual(AiBudget.current().budget_micros, 10_000_000)

        # 管理员边界校验
        self.client.force_login(self.staff)
        invalid_inputs = ("", "abc", "0", "-5", "12.345", "10000.01", "2.49")
        for raw in invalid_inputs:
            with self.subTest(budget_yuan=raw):
                resp = self.client.post(self.url, {"action": "update", "budget_yuan": raw})
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.context["budget_error"])
                self.assertEqual(AiBudget.current().budget_micros, 10_000_000)

        # 合法更新
        ok_resp = self.client.post(self.url, {"action": "update", "budget_yuan": "18.50"}, follow=True)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(AiBudget.current().budget_micros, 18_500_000)
        self.assertIn("剩余 ¥16.00 / ¥18.50", ok_resp.content.decode("utf-8"))

        # 重置回默认上限 ¥10.00（不抹去已花费记录）
        reset_resp = self.client.post(self.url, {"action": "reset"}, follow=True)
        self.assertEqual(reset_resp.status_code, 200)
        budget = AiBudget.current()
        self.assertEqual(budget.budget_micros, 1000 * MICROS_PER_CENT)
        self.assertEqual(budget.spent_micros, 2_400_000)
        self.assertEqual(budget.reserved_micros, 100_000)

        # 当已消耗+预留超过默认 ¥10.00 时，重置应被拒绝
        AiBudget.objects.filter(pk=1).update(budget_micros=20_000_000, spent_micros=12_000_000, reserved_micros=0)
        blocked_reset = self.client.post(self.url, {"action": "reset"})
        self.assertEqual(blocked_reset.status_code, 200)
        self.assertTrue(blocked_reset.context["budget_error"])
        self.assertEqual(AiBudget.current().budget_micros, 20_000_000)

