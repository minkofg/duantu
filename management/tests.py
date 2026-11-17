"""/manage/ 轻量化管理门户底座、权限、导航与入口切换测试。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import os
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogDataset,
    CatalogState,
    DurationSourceKind,
    Place,
    PlaceKind,
    PlaceVersion,
    Tag,
    ValueStatus,
    VerificationStatus,
)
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
    ConditionVersion,
    GenerationOutcome,
    GenerationRequest,
    GenerationSource,
    IdempotencyRecord,
    MICROS_PER_CENT,
    MultiDayPlan,
    PlanVersion,
    SearchRun,
    SearchStatus,
    Trip,
)
from accounts.models import Profile
from sharing.models import (
    CommentStatus,
    PublicRoute,
    PublicRouteComment,
    PublicRouteVersion,
    PublicStatus,
    ReviewAction,
    ReviewLog,
)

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
                elif route_name == "management:places":
                    self.assertIn("景点管理", body)
                    self.assertIn("启用状态", body)
                elif route_name == "management:moderation":
                    self.assertIn("内容审核", body)
                    self.assertIn("公开路线", body)
                    self.assertIn("审核日志", body)
                elif route_name == "management:stats":
                    self.assertIn("运行统计", body)
                    self.assertIn("规划总次数", body)
                elif route_name == "management:experiments":
                    self.assertIn("算法对比", body)
                    self.assertIn("纯遗传算法", body)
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


class ManagePlacesTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.password = "Passw0rd!2026"
        self.user = User.objects.create_user("places-normal", password=self.password)
        self.staff = User.objects.create_user("places-staff", password=self.password, is_staff=True)
        self.list_url = reverse("management:places")
        self.create_url = reverse("management:place_create")

        self.tag_history = Tag.objects.create(slug="历史", name="历史", is_active=True)
        self.tag_nature = Tag.objects.create(slug="自然", name="自然", is_active=True)
        self.tag_inactive = Tag.objects.create(slug="已停用标签", name="已停用标签", is_active=False)

        self.dataset = CatalogDataset.objects.create(
            key="REAL-TEST-PLACES", title="真实景点测试集", is_synthetic=False, planning_ready=True
        )
        self.attraction = Place.objects.create(
            code="REAL-P1",
            name="岳麓书院",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            is_synthetic=False,
            dataset=self.dataset,
            verification_status=VerificationStatus.VERIFIED,
            planning_allowed=True,
        )
        self.attraction.tags.add(self.tag_history)
        self.attraction_v1 = PlaceVersion.objects.create(
            place=self.attraction,
            version_no=1,
            ticket_status=ValueStatus.KNOWN,
            ticket_cents=4000,
            duration_status=ValueStatus.KNOWN,
            visit_duration_seconds=5400,
            duration_source_kind=DurationSourceKind.ENGINEERING_PARAMETER,
            window_status=ValueStatus.KNOWN,
            open_windows=[[32400, 61200]],
            requires_reservation=True,
            requires_reservation_status=ValueStatus.KNOWN,
            rest_allowed=False,
            rest_allowed_status=ValueStatus.KNOWN,
            closure_rules={"weekday_closed": [1], "closed_dates": [], "note": "周一闭馆"},
            source_metadata={"provenance": {"source": "manual-test"}},
            source_name="官网公告",
        )

        self.origin = Place.objects.create(
            code="REAL-O1",
            name="五一广场起点",
            kind=PlaceKind.ORIGIN,
            is_enabled=True,
            is_synthetic=False,
            dataset=self.dataset,
            verification_status=VerificationStatus.VERIFIED,
            planning_allowed=True,
        )
        PlaceVersion.objects.create(
            place=self.origin,
            version_no=1,
            ticket_status=ValueStatus.NOT_APPLICABLE,
            duration_status=ValueStatus.NOT_APPLICABLE,
            window_status=ValueStatus.NOT_APPLICABLE,
            rest_allowed=True,
            rest_allowed_status=ValueStatus.KNOWN,
        )

        self.synthetic_place = Place.objects.create(
            code="SYN-TEST-ONLY",
            name="合成测试夹具景点_HIDDEN",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            is_synthetic=True,
        )
        PlaceVersion.objects.create(
            place=self.synthetic_place,
            version_no=1,
            ticket_status=ValueStatus.KNOWN,
            ticket_cents=1000,
            duration_status=ValueStatus.KNOWN,
            visit_duration_seconds=3600,
            duration_source_kind=DurationSourceKind.SYNTHETIC_FIXTURE,
            window_status=ValueStatus.KNOWN,
            open_windows=[[32400, 61200]],
        )

    def test_list_hides_synthetic_renders_exact_five_columns_and_supports_filters(self):
        import re

        self.client.force_login(self.staff)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")

        # 严格校验表头只保留 5 列
        headers = re.findall(r"<th\b[^>]*>(.*?)</th>", body, flags=re.S)
        self.assertEqual(
            [item.strip() for item in headers],
            ["名称", "类型（景点/起点）", "参考门票与时长", "启用状态", "最近更新"],
        )

        # 默认隐藏合成测试数据
        self.assertIn("岳麓书院", body)
        self.assertIn("¥40.00 · 90 分钟", body)
        self.assertIn("五一广场起点", body)
        self.assertNotIn("合成测试夹具景点_HIDDEN", body)
        self.assertNotIn("SYN-TEST-ONLY", body)

        # 快捷切换：仅看景点 / 仅看预设起点
        only_attractions = self.client.get(self.list_url, {"kind": "attraction"})
        self.assertEqual([r.code for r in only_attractions.context["rows"]], ["REAL-P1"])

        only_origins = self.client.get(self.list_url, {"kind": "origin"})
        self.assertEqual([r.code for r in only_origins.context["rows"]], ["REAL-O1"])

        # 按名称搜索
        search_resp = self.client.get(self.list_url, {"q": "书院"})
        self.assertEqual([r.code for r in search_resp.context["rows"]], ["REAL-P1"])

        # 无结果空态
        empty_resp = self.client.get(self.list_url, {"q": "不存在的景点名称"})
        self.assertEqual(len(empty_resp.context["rows"]), 0)
        self.assertIn("没有符合条件的真实景点或预设起点", empty_resp.content.decode("utf-8"))

        # 分页保留筛选条件
        for idx in range(21):
            Place.objects.create(
                code=f"REAL-PAGE-{idx:02d}",
                name=f"分页景点-{idx:02d}",
                kind=PlaceKind.ATTRACTION,
                is_synthetic=False,
            )
        page1 = self.client.get(self.list_url, {"kind": "attraction", "q": "分页景点"})
        self.assertEqual(page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(page1.context["rows"]), 20)
        self.assertIn("kind=attraction", page1.content.decode("utf-8"))

        page2 = self.client.get(self.list_url, {"kind": "attraction", "q": "分页景点", "page": 2})
        self.assertEqual(len(page2.context["rows"]), 1)

    def test_quick_toggle_uses_catalog_maintenance_and_blocks_synthetic_and_non_staff(self):
        before_rev = CatalogState.current()

        # 非管理员不可操作
        self.client.force_login(self.user)
        denied = self.client.post(
            self.list_url,
            {"place_id": self.attraction.pk, "action": "disable"},
        )
        self.assertIn(denied.status_code, (302, 403))
        self.attraction.refresh_from_db()
        self.assertTrue(self.attraction.is_enabled)
        self.assertEqual(CatalogState.current(), before_rev)

        # 管理员列表一键停用，保留筛选条件并推进 1 次 revision
        self.client.force_login(self.staff)
        disable_resp = self.client.post(
            self.list_url,
            {"place_id": self.attraction.pk, "action": "disable", "kind": "attraction", "q": "书院"},
            follow=True,
        )
        self.assertEqual(disable_resp.status_code, 200)
        self.assertEqual(disable_resp.redirect_chain[-1][0], f"{self.list_url}?kind=attraction&q=%E4%B9%A6%E9%99%A2")
        self.attraction.refresh_from_db()
        self.assertFalse(self.attraction.is_enabled)
        self.assertEqual(CatalogState.current(), before_rev + 1)
        self.assertIn("已停用「岳麓书院」", disable_resp.content.decode("utf-8"))

        # 重复提交相同状态不虚增 revision
        noop_resp = self.client.post(
            self.list_url,
            {"place_id": self.attraction.pk, "action": "disable"},
            follow=True,
        )
        self.assertEqual(noop_resp.status_code, 200)
        self.assertEqual(CatalogState.current(), before_rev + 1)

        # 一键重新启用
        enable_resp = self.client.post(
            self.list_url,
            {"place_id": self.attraction.pk, "action": "enable"},
            follow=True,
        )
        self.assertEqual(enable_resp.status_code, 200)
        self.attraction.refresh_from_db()
        self.assertTrue(self.attraction.is_enabled)
        self.assertEqual(CatalogState.current(), before_rev + 2)

        # 合成节点不可通过 /manage/places/ 切换或打开编辑
        syn_toggle = self.client.post(
            self.list_url,
            {"place_id": self.synthetic_place.pk, "action": "disable"},
            follow=True,
        )
        self.assertIn("未找到对应的真实景点或预设起点", syn_toggle.content.decode("utf-8"))
        self.synthetic_place.refresh_from_db()
        self.assertTrue(self.synthetic_place.is_enabled)
        self.assertEqual(CatalogState.current(), before_rev + 2)
        self.assertEqual(self.client.get(reverse("management:place_edit", args=[self.synthetic_place.pk])).status_code, 404)

    def test_one_step_create_attraction_and_origin_generates_v1_and_bumps_revision(self):
        self.client.force_login(self.staff)
        get_resp = self.client.get(self.create_url)
        self.assertEqual(get_resp.status_code, 200)

        before_rev = CatalogState.current()
        create_resp = self.client.post(
            self.create_url,
            {
                "name": "湖南省植物园",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "0",
                "visit_duration_minutes": "120",
                "window_start": ["08:00", "13:30"],
                "window_end": ["12:00", "17:30"],
                "tags": [str(self.tag_nature.pk)],
                "is_enabled": "on",
            },
            follow=True,
        )
        self.assertEqual(create_resp.status_code, 200)
        self.assertEqual(CatalogState.current(), before_rev + 1)

        created = Place.objects.get(name="湖南省植物园")
        self.assertFalse(created.is_synthetic)
        self.assertTrue(created.is_enabled)
        self.assertEqual(created.kind, PlaceKind.ATTRACTION)
        self.assertEqual(list(created.tags.values_list("slug", flat=True)), ["自然"])
        v1 = created.latest_version()
        self.assertIsNotNone(v1)
        self.assertEqual(v1.version_no, 1)
        self.assertEqual(v1.ticket_status, ValueStatus.KNOWN)
        self.assertEqual(v1.ticket_cents, 0)
        self.assertEqual(v1.duration_status, ValueStatus.KNOWN)
        self.assertEqual(v1.visit_duration_seconds, 7200)
        self.assertEqual(v1.duration_source_kind, DurationSourceKind.ENGINEERING_PARAMETER)
        self.assertEqual(v1.window_status, ValueStatus.KNOWN)
        self.assertEqual(v1.open_windows, [[28800, 43200], [48600, 63000]])

        # 一步新增预设起点：门票与时长留空按 not_applicable 记录
        origin_resp = self.client.post(
            self.create_url,
            {
                "name": "长沙南站东广场",
                "kind": PlaceKind.ORIGIN,
                "ticket_yuan": "",
                "visit_duration_minutes": "",
                "window_start": [""],
                "window_end": [""],
                "is_enabled": "on",
            },
            follow=True,
        )
        self.assertEqual(origin_resp.status_code, 200)
        self.assertEqual(CatalogState.current(), before_rev + 2)
        created_origin = Place.objects.get(name="长沙南站东广场")
        self.assertFalse(created_origin.is_synthetic)
        origin_v1 = created_origin.latest_version()
        self.assertEqual(origin_v1.ticket_status, ValueStatus.NOT_APPLICABLE)
        self.assertIsNone(origin_v1.ticket_cents)
        self.assertEqual(origin_v1.duration_status, ValueStatus.NOT_APPLICABLE)
        self.assertIsNone(origin_v1.visit_duration_seconds)

    def test_one_step_update_creates_immutable_new_version_without_overwriting_referenced_version(self):
        # 构造历史行程与 PlanVersion 引用 v1
        trip = Trip.objects.create(
            owner=self.user,
            name="历史行程",
            trip_date=date(2026, 11, 18),
            frozen_versions={self.attraction.code: str(self.attraction_v1.pk)},
        )
        condition_v1 = ConditionVersion.objects.create(
            trip=trip,
            version_no=1,
            origin=self.origin,
            trip_date=date(2026, 11, 18),
            depart_sod=32400,
            deadline_sod=64800,
            budget_cents=10000,
        )
        plan = PlanVersion.objects.create(
            trip=trip,
            version_no=1,
            condition_version=condition_v1,
            order=[self.attraction.code],
            used_versions={self.attraction.code: str(self.attraction_v1.pk)},
        )

        self.client.force_login(self.staff)
        edit_url = reverse("management:place_edit", args=[self.attraction.pk])
        get_resp = self.client.get(edit_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertTrue(get_resp.context["kind_locked"])

        before_rev = CatalogState.current()

        # 未改任何值提交不新建版本、不推进 revision
        noop_resp = self.client.post(
            edit_url,
            {
                "name": "岳麓书院",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "40.00",
                "visit_duration_minutes": "90",
                "window_start": ["09:00"],
                "window_end": ["17:00"],
                "tags": [str(self.tag_history.pk)],
                "is_enabled": "on",
            },
            follow=True,
        )
        self.assertEqual(noop_resp.status_code, 200)
        self.assertEqual(CatalogState.current(), before_rev)
        self.assertEqual(self.attraction.versions.count(), 1)

        # 被引用的节点不允许篡改 kind
        tampered_kind = self.client.post(
            edit_url,
            {
                "name": "岳麓书院",
                "kind": PlaceKind.ORIGIN,
                "ticket_yuan": "45.00",
                "visit_duration_minutes": "100",
                "window_start": ["09:00"],
                "window_end": ["17:00"],
                "tags": [str(self.tag_history.pk)],
                "is_enabled": "on",
            },
        )
        self.assertEqual(tampered_kind.status_code, 200)
        self.assertTrue(tampered_kind.context["form_errors"])
        self.assertEqual(CatalogState.current(), before_rev)
        self.assertEqual(self.attraction.versions.count(), 1)

        # 合法更新门票、时长、开放时段与标签：自动生成 v2，保留 v1 不被覆盖
        update_resp = self.client.post(
            edit_url,
            {
                "name": "岳麓书院（东门）",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "45.50",
                "visit_duration_minutes": "105",
                "window_start": ["08:30"],
                "window_end": ["17:30"],
                "tags": [str(self.tag_history.pk), str(self.tag_nature.pk)],
                "is_enabled": "on",
            },
            follow=True,
        )
        self.assertEqual(update_resp.status_code, 200)
        self.assertEqual(CatalogState.current(), before_rev + 1)

        self.attraction.refresh_from_db()
        self.assertEqual(self.attraction.name, "岳麓书院（东门）")
        self.assertEqual(
            sorted(self.attraction.tags.values_list("slug", flat=True)),
            ["历史", "自然"],
        )
        self.assertEqual(self.attraction.versions.count(), 2)

        # 校验新版本 v2
        v2 = self.attraction.latest_version()
        self.assertEqual(v2.version_no, 2)
        self.assertEqual(v2.ticket_cents, 4550)
        self.assertEqual(v2.visit_duration_seconds, 6300)
        self.assertEqual(v2.open_windows, [[30600, 63000]])
        # 保留既有未在简表编辑的约束与来源字段
        self.assertTrue(v2.requires_reservation)
        self.assertEqual(v2.requires_reservation_status, ValueStatus.KNOWN)
        self.assertEqual(v2.closure_rules, {"weekday_closed": [1], "closed_dates": [], "note": "周一闭馆"})
        self.assertEqual(v2.source_metadata, {"provenance": {"source": "manual-test"}})

        # 校验历史引用版本 v1 丝毫未变
        self.attraction_v1.refresh_from_db()
        self.assertEqual(self.attraction_v1.version_no, 1)
        self.assertEqual(self.attraction_v1.ticket_cents, 4000)
        self.assertEqual(self.attraction_v1.visit_duration_seconds, 5400)
        self.assertEqual(self.attraction_v1.open_windows, [[32400, 61200]])
        trip.refresh_from_db()
        plan.refresh_from_db()
        self.assertEqual(trip.frozen_versions[self.attraction.code], str(self.attraction_v1.pk))
        self.assertEqual(plan.used_versions[self.attraction.code], str(self.attraction_v1.pk))

    def test_form_validation_rejects_invalid_inputs_without_bumping_revision(self):
        self.client.force_login(self.staff)
        before_rev = CatalogState.current()
        before_places = Place.objects.count()

        bad_payloads = [
            {
                "name": "",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "10",
                "visit_duration_minutes": "60",
            },
            {
                "name": "非法票价",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "-5",
                "visit_duration_minutes": "60",
            },
            {
                "name": "小数超位",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "12.345",
                "visit_duration_minutes": "60",
            },
            {
                "name": "非法时长",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "10",
                "visit_duration_minutes": "30.5",
            },
            {
                "name": "开放时间倒挂",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "10",
                "visit_duration_minutes": "60",
                "window_start": ["17:00"],
                "window_end": ["09:00"],
            },
            {
                "name": "开放时间缺结束",
                "kind": PlaceKind.ATTRACTION,
                "ticket_yuan": "10",
                "visit_duration_minutes": "60",
                "window_start": ["09:00"],
                "window_end": [""],
            },
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                resp = self.client.post(self.create_url, payload)
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.context["form_errors"])

        self.assertEqual(Place.objects.count(), before_places)
        self.assertEqual(CatalogState.current(), before_rev)

    def test_place_create_and_edit_reject_non_staff_on_get_and_post(self):
        edit_url = reverse("management:place_edit", args=[self.attraction.pk])
        for actor in (None, self.user):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            for url in (self.create_url, edit_url):
                get_resp = self.client.get(url)
                self.assertIn(get_resp.status_code, (302, 403))
                post_resp = self.client.post(
                    url,
                    {
                        "name": "未授权篡改",
                        "kind": PlaceKind.ATTRACTION,
                        "ticket_yuan": "99",
                        "visit_duration_minutes": "30",
                    },
                )
                self.assertIn(post_resp.status_code, (302, 403))
        self.attraction.refresh_from_db()
        self.assertEqual(self.attraction.name, "岳麓书院")


class ManageModerationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.password = "Passw0rd!2026"
        self.author = User.objects.create_user("mod-author", password=self.password)
        Profile.objects.create(user=self.author, nickname="漫游作者")
        self.commenter = User.objects.create_user("mod-commenter", password=self.password)
        Profile.objects.create(user=self.commenter, nickname="热心游客")
        self.inactive_staff = User.objects.create_user(
            "mod-inactive-staff", password=self.password, is_staff=True, is_active=False
        )
        self.staff = User.objects.create_user("mod-staff", password=self.password, is_staff=True)
        self.url = reverse("management:moderation")

        self.private_trip = Trip.objects.create(
            owner=self.author,
            name="绝密私人行程_MOD_SECRET",
            trip_date=date(2026, 11, 20),
        )
        self.route = PublicRoute.objects.create(
            owner=self.author,
            source_trip=self.private_trip,
            title="橘子洲岳麓山经典一日游",
            summary="从五一广场出发，串联岳麓山与橘子洲的轻松单日路线。",
            author_nickname="漫游作者",
            status=PublicStatus.PUBLISHED,
        )
        self.route_v1 = PublicRouteVersion.objects.create(
            public_route=self.route,
            version_no=1,
            projection={"title": self.route.title, "stops": [{"code": "CS-01", "name": "岳麓山"}]},
            basis={"catalog_revision": 1},
        )
        self.route.latest_version = self.route_v1
        self.route.save(update_fields=["latest_version"])

        self.hidden_route = PublicRoute.objects.create(
            owner=self.author,
            title="已下架测试路线",
            summary="该路线已下架。",
            author_nickname="漫游作者",
            status=PublicStatus.HIDDEN,
        )
        self.deleted_route = PublicRoute.objects.create(
            owner=self.author,
            title="作者已删除路线",
            author_nickname="漫游作者",
            status=PublicStatus.DELETED,
        )

        self.comment = PublicRouteComment.objects.create(
            public_route=self.route,
            author=self.commenter,
            body="这条路线节奏很舒服，周末实测可行。",
            status=CommentStatus.VISIBLE,
        )
        self.hidden_comment = PublicRouteComment.objects.create(
            public_route=self.route,
            author=self.commenter,
            body="先前已被隐藏的推广回复",
            status=CommentStatus.HIDDEN,
            hidden_reason="包含外链推广",
        )

    def test_tabs_search_status_filter_pagination_and_log_drawer(self):
        self.client.force_login(self.staff)

        # 默认进入公开路线页签
        routes_resp = self.client.get(self.url)
        self.assertEqual(routes_resp.status_code, 200)
        routes_body = routes_resp.content.decode("utf-8")
        self.assertEqual(routes_resp.context["active_tab"], "routes")
        self.assertIn("公开路线", routes_body)
        self.assertIn("用户评论", routes_body)
        self.assertIn("审核日志", routes_body)
        self.assertIn("橘子洲岳麓山经典一日游", routes_body)
        self.assertIn("漫游作者", routes_body)
        self.assertIn("下架路线", routes_body)
        self.assertNotIn("这条路线节奏很舒服", routes_body)

        # 切换到用户评论页签
        comments_resp = self.client.get(self.url, {"tab": "comments"})
        self.assertEqual(comments_resp.status_code, 200)
        comments_body = comments_resp.content.decode("utf-8")
        self.assertEqual(comments_resp.context["active_tab"], "comments")
        self.assertIn("这条路线节奏很舒服", comments_body)
        self.assertIn("热心游客", comments_body)
        self.assertIn("隐藏评论", comments_body)
        self.assertIn("逻辑删除评论", comments_body)

        # 状态筛选与关键字搜索
        only_hidden = self.client.get(self.url, {"tab": "routes", "status": PublicStatus.HIDDEN})
        self.assertEqual([r.id for r in only_hidden.context["rows"]], [self.hidden_route.pk])

        search_comment = self.client.get(self.url, {"tab": "comments", "q": "推广"})
        self.assertEqual([r.id for r in search_comment.context["rows"]], [self.hidden_comment.pk])

        # 评论分页保留 tab 与筛选条件
        for idx in range(21):
            PublicRouteComment.objects.create(
                public_route=self.route,
                author=self.commenter,
                body=f"分页评论条目-{idx:02d}",
                status=CommentStatus.VISIBLE,
            )
        page1 = self.client.get(self.url, {"tab": "comments", "q": "分页评论条目"})
        self.assertEqual(page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(page1.context["rows"]), 20)
        page1_body = page1.content.decode("utf-8")
        self.assertIn("tab=comments", page1_body)

        page2 = self.client.get(self.url, {"tab": "comments", "q": "分页评论条目", "page": 2})
        self.assertEqual(len(page2.context["rows"]), 1)

    def test_reason_length_validation_and_empty_reason_rejection(self):
        self.client.force_login(self.staff)
        before_rev = self.route.revision
        before_comment_rev = self.comment.revision

        # 空理由 / 纯空白被拒绝，不写日志不改状态
        for bad_reason in ("", "   "):
            resp = self.client.post(
                self.url,
                {
                    "action": "takedown_route",
                    "target_id": self.route.pk,
                    "reason": bad_reason,
                    "tab": "routes",
                },
                follow=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("请填写下架理由", resp.content.decode("utf-8"))

            c_resp = self.client.post(
                self.url,
                {
                    "action": "hide_comment",
                    "target_id": self.comment.pk,
                    "reason": bad_reason,
                    "tab": "comments",
                },
                follow=True,
            )
            self.assertEqual(c_resp.status_code, 200)
            self.assertIn("请填写处理理由", c_resp.content.decode("utf-8"))

        # 超过 200 字被拒绝，不截断、不改状态、不写日志
        too_long = "违" * 201
        for action, target_id, tab in (
            ("takedown_route", self.route.pk, "routes"),
            ("hide_comment", self.comment.pk, "comments"),
            ("delete_comment", self.comment.pk, "comments"),
        ):
            with self.subTest(action=action):
                resp = self.client.post(
                    self.url,
                    {"action": action, "target_id": target_id, "reason": too_long, "tab": tab},
                    follow=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("审核理由最多填写 200 个字", resp.content.decode("utf-8"))

        self.route.refresh_from_db()
        self.comment.refresh_from_db()
        self.assertEqual(self.route.status, PublicStatus.PUBLISHED)
        self.assertEqual(self.route.revision, before_rev)
        self.assertEqual(self.comment.status, CommentStatus.VISIBLE)
        self.assertEqual(self.comment.revision, before_comment_rev)
        self.assertEqual(ReviewLog.objects.count(), 0)

        # 恰好 200 字允许提交并完整写入 ReviewLog
        exact_200 = "规" * 200
        ok_resp = self.client.post(
            self.url,
            {"action": "hide_comment", "target_id": self.comment.pk, "reason": exact_200, "tab": "comments"},
            follow=True,
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, CommentStatus.HIDDEN)
        log = ReviewLog.objects.get(target_type="comment", target_id=self.comment.pk)
        self.assertEqual(log.reason, exact_200)

    def test_takedown_route_preserves_content_versions_and_writes_review_log(self):
        self.client.force_login(self.staff)
        before_title = self.route.title
        before_summary = self.route.summary
        before_versions_count = self.route.versions.count()

        resp = self.client.post(
            self.url,
            {
                "action": "takedown_route",
                "target_id": self.route.pk,
                "reason": "  包含广告引流链接  ",
                "tab": "routes",
                "q": "橘子洲",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.redirect_chain[-1][0], f"{self.url}?q=%E6%A9%98%E5%AD%90%E6%B4%B2")
        body = resp.content.decode("utf-8")
        self.assertIn("已下架公开路线「橘子洲岳麓山经典一日游」", body)
        self.assertIn("包含广告引流链接", body)

        self.route.refresh_from_db()
        self.assertEqual(self.route.status, PublicStatus.HIDDEN)
        self.assertEqual(self.route.title, before_title)
        self.assertEqual(self.route.summary, before_summary)
        self.assertEqual(self.route.versions.count(), before_versions_count)
        self.route_v1.refresh_from_db()
        self.assertEqual(self.route_v1.projection["title"], before_title)

        log = ReviewLog.objects.get(target_type="public_route", target_id=self.route.pk)
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.action, ReviewAction.TAKEDOWN_ROUTE)
        self.assertEqual(log.reason, "包含广告引流链接")
        self.assertEqual((log.before_status, log.after_status), (PublicStatus.PUBLISHED, PublicStatus.HIDDEN))

        # 公开详情不可再访问
        self.assertEqual(self.client.get(reverse("sharing:public_detail", args=[self.route.pk])).status_code, 404)

        # 重复下架已下架路线与下架已删除路线均被拦截，不产生多余日志
        repeat_resp = self.client.post(
            self.url,
            {"action": "takedown_route", "target_id": self.route.pk, "reason": "重复下架", "tab": "routes"},
            follow=True,
        )
        self.assertIn("已是下架状态", repeat_resp.content.decode("utf-8"))
        deleted_resp = self.client.post(
            self.url,
            {"action": "takedown_route", "target_id": self.deleted_route.pk, "reason": "尝试下架已删除", "tab": "routes"},
            follow=True,
        )
        self.assertIn("已删除的公开路线不能再下架", deleted_resp.content.decode("utf-8"))
        self.assertEqual(ReviewLog.objects.count(), 1)

    def test_hide_and_logical_delete_comment_write_logs_without_physical_delete(self):
        self.client.force_login(self.staff)
        original_body = self.comment.body

        # 先隐藏评论
        hide_resp = self.client.post(
            self.url,
            {
                "action": "hide_comment",
                "target_id": self.comment.pk,
                "reason": "言语不文明",
                "tab": "comments",
            },
            follow=True,
        )
        self.assertEqual(hide_resp.status_code, 200)
        self.assertEqual(hide_resp.redirect_chain[-1][0], f"{self.url}?tab=comments")
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, CommentStatus.HIDDEN)
        self.assertEqual(self.comment.hidden_reason, "言语不文明")
        self.assertEqual(self.comment.body, original_body)

        hide_log = ReviewLog.objects.get(target_type="comment", target_id=self.comment.pk, action=ReviewAction.HIDE_COMMENT)
        self.assertEqual((hide_log.before_status, hide_log.after_status), (CommentStatus.VISIBLE, CommentStatus.HIDDEN))
        self.assertEqual(hide_log.reason, "言语不文明")

        # 对已隐藏评论执行逻辑删除：保留数据库行与原文，不物理删除
        del_resp = self.client.post(
            self.url,
            {
                "action": "delete_comment",
                "target_id": self.comment.pk,
                "reason": "升级为逻辑删除",
                "tab": "comments",
            },
            follow=True,
        )
        self.assertEqual(del_resp.status_code, 200)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, CommentStatus.DELETED)
        self.assertEqual(self.comment.hidden_reason, "升级为逻辑删除")
        self.assertEqual(self.comment.body, original_body)

        del_log = ReviewLog.objects.get(target_type="comment", target_id=self.comment.pk, action=ReviewAction.DELETE_COMMENT)
        self.assertEqual((del_log.before_status, del_log.after_status), (CommentStatus.HIDDEN, CommentStatus.DELETED))
        self.assertEqual(del_log.actor, self.staff)

        # 审核日志抽屉可渲染两条记录
        body_html = del_resp.content.decode("utf-8")
        self.assertIn("隐藏评论", body_html)
        self.assertIn("删除评论", body_html)
        self.assertIn("升级为逻辑删除", body_html)

    def test_permission_isolation_and_privacy_boundary(self):
        # 未登录、普通用户、停用员工均无法访问或提交审核动作
        for actor in (None, self.author, self.inactive_staff):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            get_resp = self.client.get(self.url)
            self.assertIn(get_resp.status_code, (302, 403))
            post_route = self.client.post(
                self.url,
                {"action": "takedown_route", "target_id": self.route.pk, "reason": "越权下架"},
            )
            self.assertIn(post_route.status_code, (302, 403))
            post_comment = self.client.post(
                self.url,
                {"action": "delete_comment", "target_id": self.comment.pk, "reason": "越权删评"},
            )
            self.assertIn(post_comment.status_code, (302, 403))

        self.route.refresh_from_db()
        self.comment.refresh_from_db()
        self.assertEqual(self.route.status, PublicStatus.PUBLISHED)
        self.assertEqual(self.comment.status, CommentStatus.VISIBLE)
        self.assertEqual(ReviewLog.objects.count(), 0)

        # 构造私人对话与执行记录，确认工作台双页签均不泄漏私人内容
        place = Place.objects.create(code="MOD-PRIV-P1", name="绝密景点_MOD_PLACE", kind=PlaceKind.ATTRACTION)
        TripPayment.objects.create(trip=self.private_trip, place=place, amount_cents=1800)
        batch = AiBatch.objects.create(
            owner=self.author,
            trip=self.private_trip,
            kind=AiBatchKind.CLARIFY,
            request_key="mod-secret-req",
            input_snapshot={"user_message": "绝密AI输入_MOD_CHAT"},
        )
        AiCall.objects.create(
            batch=batch,
            stage="interpret",
            request_excerpt="绝密AI请求_MOD_REQ",
            response_excerpt="绝密AI回复_MOD_RESP",
        )
        ConditionPatch.objects.create(
            owner=self.author,
            trip=self.private_trip,
            batch=batch,
            reply="绝密AI确认_MOD_PATCH",
            note="绝密笔记_MOD_NOTE",
        )

        self.client.force_login(self.staff)
        for tab in ("routes", "comments"):
            page = self.client.get(self.url, {"tab": tab})
            self.assertEqual(page.status_code, 200)
            html = page.content.decode("utf-8")
            for secret in (
                "绝密私人行程_MOD_SECRET",
                "绝密景点_MOD_PLACE",
                "绝密AI输入_MOD_CHAT",
                "绝密AI请求_MOD_REQ",
                "绝密AI回复_MOD_RESP",
                "绝密AI确认_MOD_PATCH",
                "绝密笔记_MOD_NOTE",
                "/planning/trips/",
                "/execution/",
            ):
                self.assertNotIn(secret, html)


class ManageStatsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user("stats-user", password="Passw0rd!2026")
        self.inactive_staff = User.objects.create_user(
            "stats-inactive-staff", password="Passw0rd!2026", is_staff=True, is_active=False
        )
        self.staff = User.objects.create_user("stats-staff", password="Passw0rd!2026", is_staff=True)
        self.url = reverse("management:stats")

    def test_empty_database_zero_denominator_and_permission_isolation(self):
        for actor in (None, self.user, self.inactive_staff):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            resp = self.client.get(self.url)
            self.assertIn(resp.status_code, (302, 403))

        self.client.force_login(self.staff)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        for label in ("规划总次数", "规划成功率", "平均生成耗时", "AI 累计估算花费", "热门景点 Top 5", "兴趣标签 Top 5"):
            self.assertIn(label, body)
        self.assertIn("不适用", body)
        self.assertNotIn("0.0%", body)
        self.assertIn("¥0.00", body)

    def test_merged_summary_type_date_outcome_filters_and_top5(self):
        origin = Place.objects.create(code="ST-ORG-1", name="五一广场起点", kind=PlaceKind.ORIGIN, is_synthetic=False)
        p1 = Place.objects.create(code="ST-REAL-1", name="岳麓山", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        p2 = Place.objects.create(code="ST-REAL-2", name="橘子洲", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        p3 = Place.objects.create(code="ST-REAL-3", name="烈士公园", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        p4 = Place.objects.create(code="ST-REAL-4", name="省博物馆", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        p5 = Place.objects.create(code="ST-REAL-5", name="靖港古镇", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        p6 = Place.objects.create(code="ST-REAL-6", name="铜官窑", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        syn = Place.objects.create(code="ST-SYN-1", name="合成测试景点_ST", kind=PlaceKind.ATTRACTION, is_synthetic=True)

        Tag.objects.create(slug="历史", name="历史")
        Tag.objects.create(slug="自然", name="自然")
        Tag.objects.create(slug="亲子", name="亲子")
        Tag.objects.create(slug="科普", name="科普")
        Tag.objects.create(slug="园林", name="园林")
        Tag.objects.create(slug="宗教", name="宗教")

        trip = Trip.objects.create(owner=self.user, name="绝密私人行程_STATS", trip_date=date(2026, 11, 20))
        cv = ConditionVersion.objects.create(
            trip=trip,
            version_no=1,
            origin=origin,
            trip_date=date(2026, 11, 20),
            depart_sod=32400,
            deadline_sod=64800,
            budget_cents=20000,
            interest_tags=["历史", "自然", "亲子", "科普", "园林"],
            candidate_codes=[p1.code, p2.code, syn.code],
        )
        # 产生 Top 5 景点（排除起点与合成景点）
        for idx, order in enumerate(
            [
                [p1.code, p2.code, p3.code, p4.code, p5.code, origin.code, syn.code],
                [p1.code, p2.code, p3.code, p4.code],
                [p1.code, p2.code, p3.code],
                [p1.code, p2.code],
                [p1.code],
                [p6.code],
            ],
            start=1,
        ):
            PlanVersion.objects.create(trip=trip, version_no=idx, condition_version=cv, order=order)

        MultiDayPlan.objects.create(
            owner=self.user,
            name="绝密跨日行程_STATS",
            start_date=date(2026, 11, 21),
            end_date=date(2026, 11, 22),
            origin=origin,
            lodging=origin,
            budget_cents=30000,
            conditions={"interest_tags": ["历史", "自然", "宗教"]},
            days=[{"date": "2026-11-21", "order": [p2.code, p5.code]}],
            catalog_revision=1,
        )

        # 单日请求：2 条正式成功 + 1 条正式失败 + 1 条 legacy（不进正式分母）
        sr1 = SearchRun.objects.create(
            owner=self.user,
            trip=trip,
            status=SearchStatus.SUCCEEDED,
            snapshot_key="snapfingerprint1234567890",
            params={"population": 40, "max_generations": 25},
            counts={"submissions": 1000, "cache_hits": 900, "calculations": 100},
            duration_ms=100,
            request_key="st-sr-1",
            stop_reason="budget_exhausted",
        )
        batch1 = AiBatch.objects.create(
            owner=self.user,
            trip=trip,
            kind=AiBatchKind.INITIAL,
            model_id="deepseek-chat",
            prompt_version="v1",
            attempts=1,
            calculations=1,
            timing={"total_ms": 300, "model_ms": 200},
            input_snapshot={"user_message": "绝密用户输入_STATS"},
            request_key="st-ab-1",
        )
        AiCall.objects.create(
            batch=batch1,
            stage="candidate",
            source="live",
            model_id="deepseek-chat",
            request_excerpt="绝密请求摘要_STATS",
            response_excerpt="绝密回复摘要_STATS",
            estimated_micros=50000,
            settled_micros=12345,
            cost_basis="estimate",
            duration_ms=200,
        )
        GenerationRequest.objects.create(
            owner=self.user,
            trip=trip,
            source=GenerationSource.MANUAL,
            status=GenerationOutcome.PASSED,
            search_run=sr1,
            ai_batch=batch1,
            request_key="st-gr-1",
            detail={"strategy": "ai_ga"},
        )
        sr2 = SearchRun.objects.create(
            owner=self.user,
            trip=trip,
            status=SearchStatus.SUCCEEDED,
            duration_ms=100,
            request_key="st-sr-2",
        )
        GenerationRequest.objects.create(
            owner=self.user,
            trip=trip,
            source=GenerationSource.MANUAL,
            status=GenerationOutcome.PASSED,
            search_run=sr2,
            request_key="st-gr-2",
        )
        GenerationRequest.objects.create(
            owner=self.user,
            trip=trip,
            source=GenerationSource.MANUAL,
            status=GenerationOutcome.NO_FEASIBLE,
            request_key="st-gr-3",
            error_code="NO_FEASIBLE",
        )
        GenerationRequest.objects.create(
            owner=self.user,
            trip=trip,
            source=GenerationSource.LEGACY,
            status=GenerationOutcome.CONSTRAINT_FAILED,
            request_key="st-gr-legacy",
        )

        # 跨日请求：1 成功（200ms）+ 1 失败（400ms）
        IdempotencyRecord.objects.create(
            owner=self.user,
            scope="multiday-metrics",
            key="st-md-1",
            payload_hash="h1",
            response_json={"status": "passed", "days": 2, "active_days": 2, "duration_ms": 200, "adopted": True},
        )
        IdempotencyRecord.objects.create(
            owner=self.user,
            scope="multiday-metrics",
            key="st-md-2",
            payload_hash="h2",
            response_json={"status": "input_error", "error_code": "INVALID_INPUT", "message": "条件不足", "duration_ms": 400},
        )

        # AI 助手请求：1 已解析（500ms）
        asst = IdempotencyRecord.objects.create(
            owner=self.user,
            scope="assistant-deepseek",
            key="st-as-1",
            payload_hash="ha1",
            response_json={"tool": "chat", "arguments": {"reply": "绝密聊天回复_STATS"}},
        )
        IdempotencyRecord.objects.create(
            owner=self.user,
            scope="assistant-metrics",
            key=str(asst.pk),
            payload_hash="ha1",
            response_json={"duration_ms": 500, "model": "deepseek-chat", "input_bytes": 12000, "history_messages_removed": 2},
        )

        AiBudget.current()
        AiBudget.objects.filter(pk=1).update(budget_micros=10_000_000, spent_micros=1_250_000)
        AiLedger.objects.create(
            call_uid="st-ledger-1",
            stage="assistant-tools",
            status=AiLedgerStatus.SETTLED,
            reserved_micros=50000,
            settled_micros=250000,
            cost_basis="estimate",
        )

        self.client.force_login(self.staff)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        kpis = resp.context["kpis"]
        # 全部总次数: 单日 4 + 跨日 2 + 助手 1 = 7
        self.assertEqual(kpis["total_count"], 7)
        # 正式分母: 单日 3 (不含 legacy) + 跨日 2 + 助手 1 = 6; 成功: 2 + 1 + 1 = 4 -> 66.7%
        self.assertEqual(kpis["formal_terminal_count"], 6)
        self.assertEqual(kpis["passed_count"], 4)
        self.assertEqual(kpis["pass_rate_display"], "66.7%")
        # 平均耗时: (300 + 100 + 200 + 400 + 500) / 5 = 300ms
        self.assertEqual(kpis["avg_duration_ms"], 300)
        self.assertEqual(kpis["ai_spend_yuan"], "1.25")

        # Top 5 景点：岳麓山(5), 橘子洲(5), 烈士公园(3), 省博物馆(2), 靖港古镇(2)，铜官窑(1)排第6被截断，合成/起点不入榜
        top_places = [item["name"] for item in resp.context["top_places"]]
        self.assertEqual(len(top_places), 5)
        self.assertIn("岳麓山", top_places)
        self.assertIn("橘子洲", top_places)
        self.assertNotIn("铜官窑", top_places)
        self.assertNotIn("合成测试景点_ST", top_places)
        self.assertNotIn("五一广场起点", top_places)

        # Top 5 标签
        top_tags = [item["name"] for item in resp.context["top_tags"]]
        self.assertEqual(len(top_tags), 5)
        self.assertEqual(top_tags[0], "历史")

        # 技术细节默认折叠，且不包含私人行程名或对话全文
        html = resp.content.decode("utf-8")
        self.assertIn("展开技术详情", html)
        self.assertNotIn("<details class=\"manage-tech-details\" open", html)
        self.assertIn("snapfingerpr", html)
        self.assertIn("12345", html)
        visible_only = re.sub(r"<template\b.*?</template>", " ", re.sub(r"<details\b.*?</details>", " ", html, flags=re.S | re.I), flags=re.S | re.I)
        for hidden_tech in ("snapfingerpr", "微元", "max_generations", "25 /", "12000"):
            self.assertNotIn(hidden_tech, visible_only)
        for secret in ("绝密私人行程_STATS", "绝密跨日行程_STATS", "绝密用户输入_STATS", "绝密请求摘要_STATS", "绝密回复摘要_STATS", "绝密聊天回复_STATS"):
            self.assertNotIn(secret, html)

        # 结果筛选（失败）仅过滤列表，不改变顶部成功率分母
        failed_resp = self.client.get(self.url, {"outcome": "failed"})
        self.assertEqual(failed_resp.context["kpis"]["pass_rate_display"], "66.7%")
        self.assertEqual(failed_resp.context["page_obj"].paginator.count, 3)

        # 切换类型到跨日
        md_resp = self.client.get(self.url, {"type": "multiday"})
        self.assertEqual(md_resp.context["kpis"]["total_count"], 2)
        self.assertEqual(md_resp.context["kpis"]["pass_rate_display"], "50.0%")

        # 日期筛选过滤空范围
        future_resp = self.client.get(self.url, {"date_from": "2099-01-01"})
        self.assertEqual(future_resp.context["kpis"]["total_count"], 0)
        self.assertEqual(future_resp.context["kpis"]["pass_rate_display"], "不适用")

    def test_pagination_across_merged_streams_without_overlap(self):
        IdempotencyRecord.objects.bulk_create(
            [
                IdempotencyRecord(
                    owner=self.user,
                    scope="assistant-deepseek",
                    key=f"st-page-{i}",
                    payload_hash=f"h-{i}",
                    response_json={"tool": "chat", "arguments": {"reply": f"绝密分页对话_{i}"}},
                )
                for i in range(25)
            ]
        )
        self.client.force_login(self.staff)
        p1 = self.client.get(self.url, {"page": 1})
        p2 = self.client.get(self.url, {"page": 2})
        self.assertEqual(len(p1.context["rows"]), 20)
        self.assertEqual(len(p2.context["rows"]), 5)
        uids_1 = {row.uid for row in p1.context["rows"]}
        uids_2 = {row.uid for row in p2.context["rows"]}
        self.assertFalse(uids_1 & uids_2)
        self.assertNotIn("绝密分页对话_0", p1.content.decode("utf-8"))


class ManageExperimentsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user("exp-normal", password="Passw0rd!2026")
        self.inactive_staff = User.objects.create_user(
            "exp-inactive-staff", password="Passw0rd!2026", is_staff=True, is_active=False
        )
        self.staff = User.objects.create_user("exp-staff", password="Passw0rd!2026", is_staff=True)
        self.url = reverse("management:experiments")

    def test_permission_and_missing_batch_directory_graceful_empty_state(self):
        for actor in (None, self.user, self.inactive_staff):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            resp = self.client.get(self.url)
            self.assertIn(resp.status_code, (302, 403))

        self.client.force_login(self.staff)
        with patch("management.experiment_services.FROZEN_BATCH_ROOT") as mock_root:
            mock_root.exists.return_value = False
            resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("暂无已冻结的算法对照实验批次", resp.content.decode("utf-8"))

    def test_frozen_batch_two_cards_collapsed_200_rows_and_paired_paging(self):
        self.client.force_login(self.staff)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")

        # 首屏突出 2 张结论对比卡
        self.assertEqual(len(resp.context["comparison_cards"]), 2)
        card_a, card_b = resp.context["comparison_cards"]
        self.assertEqual(card_a["count"], 100)
        self.assertEqual(card_b["count"], 100)
        self.assertEqual(card_a["pass_rate_display"], "80.0%")
        self.assertEqual(card_b["pass_rate_display"], "80.0%")
        self.assertIn("纯遗传算法", body)
        self.assertIn("AI 初始化", body)
        self.assertIn("80.0%", body)
        self.assertIn("¥0.07", body)

        # 200 条逐条明细默认折叠（不带 open 属性）
        self.assertFalse(resp.context["details_open"])
        self.assertIn('<details class="manage-panel manage-exp-details">', body)
        self.assertNotIn('<details class="manage-panel manage-exp-details" open>', body)
        visible_exp = re.sub(r"<details\b.*?</details>", " ", body, flags=re.S | re.I)
        for hidden_exp in ("T01-initial-baseline", "20261025", "微元"):
            self.assertNotIn(hidden_exp, visible_exp)
        self.assertEqual(resp.context["total_runs_count"], 200)
        self.assertEqual(resp.context["total_pairs_count"], 100)
        self.assertEqual(len(resp.context["pair_page"].object_list), 10)
        for pair in resp.context["pair_page"].object_list:
            self.assertEqual(len(pair), 2)
            self.assertEqual({item["group"] for item in pair}, {"random", "fixture"})

        # 翻页与筛选时自动保持明细展开且 A/B 配对不拆页、无重叠
        page2 = self.client.get(self.url, {"page": 2})
        self.assertTrue(page2.context["details_open"])
        self.assertIn('<details class="manage-panel manage-exp-details" open>', page2.content.decode("utf-8"))
        keys_1 = {(pair[0]["task_id"], pair[0]["seed"]) for pair in resp.context["pair_page"].object_list}
        keys_2 = {(pair[0]["task_id"], pair[0]["seed"]) for pair in page2.context["pair_page"].object_list}
        self.assertFalse(keys_1 & keys_2)

        filtered = self.client.get(self.url, {"task": "T01-initial-baseline", "seed": "20261025"})
        self.assertTrue(filtered.context["details_open"])
        self.assertEqual(filtered.context["filtered_pairs_count"], 1)
        self.assertEqual(len(filtered.context["pair_page"].object_list[0]), 2)
