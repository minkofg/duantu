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
from execution.models import TripPayment
from maps.config import AmapConfig
from planning.models import (
    AiBatch,
    AiBatchKind,
    AiBudget,
    AiCall,
    AiLedger,
    AiLedgerStatus,
    CandidateEntry,
    ConditionPatch,
    GenerationOutcome,
    GenerationRequest,
    GenerationSource,
    IdempotencyRecord,
    MICROS_PER_CENT,
    Trip,
)
from accounts.models import Profile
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
                elif route_name == "management:users":
                    self.assertIn("用户管理", body)
                    self.assertIn("账号状态", body)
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


class ManageUsersTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.password = "Passw0rd!2026"
        self.superuser = self.User.objects.create_superuser("root-admin", password=self.password, email="")
        Profile.objects.create(user=self.superuser, nickname="主超管")
        self.staff = self.User.objects.create_user("ops-staff", password=self.password, is_staff=True)
        Profile.objects.create(user=self.staff, nickname="运营管理员")
        self.normal = self.User.objects.create_user("alice-traveler", password=self.password)
        Profile.objects.create(user=self.normal, nickname="爱丽丝")
        self.no_profile_user = self.User.objects.create_user("bob-noprofile", password=self.password)
        self.inactive_user = self.User.objects.create_user("dormant-user", password=self.password, is_active=False)
        Profile.objects.create(user=self.inactive_user, nickname="已停用用户")
        self.url = reverse("management:users")

    def test_users_page_lists_accounts_roles_nicknames_and_statuses(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")

        for col in ("用户名", "昵称", "角色", "注册时间", "账号状态", "操作"):
            self.assertIn(col, body)
        self.assertIn("root-admin", body)
        self.assertIn("主超管", body)
        self.assertIn("超级管理员", body)
        self.assertIn("ops-staff", body)
        self.assertIn("运营管理员", body)
        self.assertIn("管理员", body)
        self.assertIn("alice-traveler", body)
        self.assertIn("爱丽丝", body)
        self.assertIn("普通用户", body)
        self.assertIn("bob-noprofile", body)
        self.assertIn("未设置", body)
        self.assertIn("dormant-user", body)
        self.assertIn("启用", body)
        self.assertIn("停用", body)

        ctx = response.context
        self.assertEqual(ctx["summary"]["total_count"], 5)
        self.assertEqual(ctx["summary"]["active_count"], 4)
        self.assertEqual(ctx["summary"]["inactive_count"], 1)
        self.assertEqual(ctx["summary"]["admin_count"], 2)

    def test_users_search_status_filter_and_pagination(self):
        for idx in range(22):
            self.User.objects.create_user(f"batch-user-{idx:02d}", password=self.password)

        self.client.force_login(self.staff)

        # 按用户名关键字搜索
        by_name = self.client.get(self.url, {"q": "ALICE"})
        self.assertEqual(by_name.status_code, 200)
        self.assertEqual([r.username for r in by_name.context["rows"]], ["alice-traveler"])

        # 按昵称关键字搜索
        by_nick = self.client.get(self.url, {"q": "运营管理"})
        self.assertEqual(by_nick.status_code, 200)
        self.assertEqual([r.username for r in by_nick.context["rows"]], ["ops-staff"])

        # 按状态筛选
        inactive_only = self.client.get(self.url, {"status": "inactive"})
        self.assertEqual(inactive_only.status_code, 200)
        self.assertEqual([r.username for r in inactive_only.context["rows"]], ["dormant-user"])

        # 组合筛选（关键字 + 状态）无匹配时展示空态
        empty_resp = self.client.get(self.url, {"q": "alice", "status": "inactive"})
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(len(empty_resp.context["rows"]), 0)
        self.assertIn("没有符合条件的用户账号", empty_resp.content.decode("utf-8"))

        # 分页保留筛选条件
        page1 = self.client.get(self.url, {"q": "batch-user", "status": "active"})
        self.assertEqual(page1.status_code, 200)
        self.assertEqual(page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(page1.context["rows"]), 20)
        self.assertIn("q=batch-user", page1.content.decode("utf-8"))
        self.assertIn("status=active", page1.content.decode("utf-8"))

        page2 = self.client.get(self.url, {"q": "batch-user", "status": "active", "page": 2})
        self.assertEqual(page2.status_code, 200)
        self.assertEqual(len(page2.context["rows"]), 2)

    def test_staff_can_deactivate_and_reactivate_user_preserving_filters(self):
        other_staff = self.User.objects.create_user("second-staff", password=self.password, is_staff=True)
        self.client.force_login(self.staff)

        # 停用普通用户，并保留搜索与状态筛选参数
        resp = self.client.post(
            self.url,
            {"user_id": self.normal.pk, "action": "deactivate", "q": "alice", "status": "all"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.redirect_chain[-1][0], f"{self.url}?q=alice")
        self.normal.refresh_from_db()
        self.assertFalse(self.normal.is_active)
        self.assertIn("已停用账号 alice-traveler", resp.content.decode("utf-8"))

        # 停用后无法登录
        test_client = self.client_class()
        self.assertFalse(test_client.login(username="alice-traveler", password=self.password))

        # 重新启用普通用户
        reactivate = self.client.post(
            self.url,
            {"user_id": self.normal.pk, "action": "activate", "q": "alice"},
            follow=True,
        )
        self.assertEqual(reactivate.status_code, 200)
        self.normal.refresh_from_db()
        self.assertTrue(self.normal.is_active)
        self.assertIn("已启用账号 alice-traveler", reactivate.content.decode("utf-8"))
        self.assertTrue(test_client.login(username="alice-traveler", password=self.password))

        # 管理员也可停用另一位普通管理员（非自身、非超级管理员）
        self.client.post(self.url, {"user_id": other_staff.pk, "action": "deactivate"})
        other_staff.refresh_from_db()
        self.assertFalse(other_staff.is_active)

    def test_self_lock_and_last_superuser_guards(self):
        # 1. 管理员不能停用自己
        self.client.force_login(self.staff)
        self_resp = self.client.post(
            self.url, {"user_id": self.staff.pk, "action": "deactivate"}, follow=True
        )
        self.assertEqual(self_resp.status_code, 200)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_active)
        self.assertIn("当前登录的管理员账号自身", self_resp.content.decode("utf-8"))

        # 2. 仅剩最后一个可用超级管理员时，任何管理员都不能停用它
        last_super_resp = self.client.post(
            self.url, {"user_id": self.superuser.pk, "action": "deactivate"}, follow=True
        )
        self.assertEqual(last_super_resp.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        self.assertIn("最后一个可用超级管理员", last_super_resp.content.decode("utf-8"))

        # 3. 存在第二个可用超级管理员时，可停用其中非自身的超级管理员
        second_super = self.User.objects.create_superuser("second-super", password=self.password, email="")
        ok_resp = self.client.post(
            self.url, {"user_id": second_super.pk, "action": "deactivate"}, follow=True
        )
        self.assertEqual(ok_resp.status_code, 200)
        second_super.refresh_from_db()
        self.assertFalse(second_super.is_active)

        # 停用后 root-admin 再次成为唯一可用超级管理员，仍受保护
        blocked_again = self.client.post(
            self.url, {"user_id": self.superuser.pk, "action": "deactivate"}, follow=True
        )
        self.assertEqual(blocked_again.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)

        # 4. 超级管理员自身也不能停用自己
        self.client.force_login(self.superuser)
        super_self = self.client.post(
            self.url, {"user_id": self.superuser.pk, "action": "deactivate"}, follow=True
        )
        self.assertEqual(super_self.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)

        # 5. 可以重新启用已停用的超级管理员
        enable_second = self.client.post(
            self.url, {"user_id": second_super.pk, "action": "activate"}, follow=True
        )
        self.assertEqual(enable_second.status_code, 200)
        second_super.refresh_from_db()
        self.assertTrue(second_super.is_active)

    def test_permission_isolation_and_invalid_post_actions(self):
        # 未登录与普通用户 POST 均拦截且不修改目标状态
        for actor in (None, self.normal):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            denied = self.client.post(self.url, {"user_id": self.no_profile_user.pk, "action": "deactivate"})
            self.assertIn(denied.status_code, (302, 403))
            self.no_profile_user.refresh_from_db()
            self.assertTrue(self.no_profile_user.is_active)

        # 管理员发送异常参数不会 500
        self.client.force_login(self.staff)
        bad_user = self.client.post(self.url, {"user_id": "999999", "action": "deactivate"}, follow=True)
        self.assertEqual(bad_user.status_code, 200)
        self.assertIn("未找到对应的用户账号", bad_user.content.decode("utf-8"))

        bad_action = self.client.post(
            self.url, {"user_id": self.normal.pk, "action": "delete_forever"}, follow=True
        )
        self.assertEqual(bad_action.status_code, 200)
        self.assertIn("不支持的账号操作", bad_action.content.decode("utf-8"))
        self.normal.refresh_from_db()
        self.assertTrue(self.normal.is_active)

    def test_privacy_boundary_excludes_private_trips_favorites_executions_and_ai_chat(self):
        place = Place.objects.create(code="PRIV-P1", name="绝密景点_SECRET_PLACE", kind=PlaceKind.ATTRACTION)
        CandidateEntry.objects.create(owner=self.normal, place=place, is_must_visit=True)
        trip = Trip.objects.create(owner=self.normal, name="绝密私人行程_SECRET_TRIP_NAME", trip_date=date(2026, 11, 20))
        TripPayment.objects.create(trip=trip, place=place, amount_cents=2500)
        batch = AiBatch.objects.create(
            owner=self.normal,
            trip=trip,
            kind=AiBatchKind.CLARIFY,
            request_key="secret-req-1",
            input_snapshot={"user_message": "绝密AI输入_SECRET_INPUT"},
        )
        AiCall.objects.create(
            batch=batch,
            stage="interpret",
            request_excerpt="绝密AI对话内容_SECRET_CHAT",
            response_excerpt="绝密AI回复_SECRET_REPLY",
        )
        ConditionPatch.objects.create(
            owner=self.normal,
            trip=trip,
            batch=batch,
            reply="绝密AI确认_SECRET_PATCH",
            note="绝密笔记_SECRET_NOTE",
        )

        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")

        for secret in (
            "绝密景点_SECRET_PLACE",
            "绝密私人行程_SECRET_TRIP_NAME",
            "绝密AI输入_SECRET_INPUT",
            "绝密AI对话内容_SECRET_CHAT",
            "绝密AI回复_SECRET_REPLY",
            "绝密AI确认_SECRET_PATCH",
            "绝密笔记_SECRET_NOTE",
            "/planning/trips/",
            "/execution/",
        ):
            self.assertNotIn(secret, body)
