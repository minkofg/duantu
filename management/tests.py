"""/manage/ 轻量化管理门户底座、权限、导航与入口切换测试。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import os
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogDataset,
    CatalogState,
    DurationSourceKind,
    Place,
    PlaceKind,
    PlaceReview,
    PlaceVersion,
    ReviewStatus,
    Tag,
    ValueStatus,
    VerificationStatus,
)
from execution.models import Correction, RestFactKind, TripDeviation, TripPayment, TripRestFact, TripVisit, VisitResult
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
    Preview,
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
    ("management:routes", "/manage/routes/", "公开路线"),
    ("management:comments", "/manage/comments/", "用户评论"),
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
                    self.assertIn(reverse("accounts:admin_login"), response["Location"])

            with self.subTest(actor="normal_user", route=route_name):
                self.client.force_login(self.user)
                response = self.client.get(url)
                self.assertIn(response.status_code, (302, 403))
                if response.status_code == 302:
                    self.assertIn(reverse("accounts:admin_login"), response["Location"])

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
                elif route_name == "management:routes":
                    self.assertIn("公开路线", body)
                    self.assertNotIn("moderationLogsDrawer", body)
                    self.assertNotIn("审核日志", body)
                elif route_name == "management:comments":
                    self.assertIn("用户评论", body)
                    self.assertNotIn("moderationLogsDrawer", body)
                    self.assertNotIn("审核日志", body)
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
        self.assertIn("待检测", body)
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
        self.assertIn("未配置", offline_resp.content.decode("utf-8"))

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

        for route_name in (
            "management:places",
            "management:routes",
            "management:comments",
            "management:stats",
            "management:experiments",
            "management:users",
        ):
            self.assertIn(f'href="{reverse(route_name)}"', body)
        self.assertEqual(body.count('class="manage-entry-card"'), 6)
        self.assertEqual(body.count('class="manage-kpi-card"'), 4)
        self.assertNotIn(f'href="{reverse("management:moderation")}"', body)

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
        Profile.objects.create(user=self.superuser, nickname="主管理员")
        self.staff = self.User.objects.create_user("ops-staff", password=self.password, is_staff=True)
        Profile.objects.create(user=self.staff, nickname="运营管理员")
        self.normal = self.User.objects.create_user("alice-traveler", password=self.password)
        Profile.objects.create(user=self.normal, nickname="爱丽丝")
        self.no_profile_user = self.User.objects.create_user("bob-noprofile", password=self.password)
        self.inactive_user = self.User.objects.create_user("dormant-user", password=self.password, is_active=False)
        Profile.objects.create(user=self.inactive_user, nickname="已停用用户")
        self.url = reverse("management:users")
        self.create_url = reverse("management:user_create")

    def test_users_page_lists_accounts_two_tier_roles_nicknames_and_statuses(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")

        for col in ("用户名", "昵称", "角色", "注册时间", "账号状态", "操作"):
            self.assertIn(col, body)
        self.assertIn(f'href="{self.create_url}"', body)
        self.assertIn("新增用户", body)
        self.assertIn("root-admin", body)
        self.assertIn("主管理员", body)
        self.assertIn("ops-staff", body)
        self.assertIn("运营管理员", body)
        self.assertIn("管理员", body)
        self.assertNotIn("超级管理员", body)
        self.assertIn("alice-traveler", body)
        self.assertIn("爱丽丝", body)
        self.assertIn("普通用户", body)
        self.assertIn("bob-noprofile", body)
        self.assertIn("未设置", body)
        self.assertIn("dormant-user", body)
        self.assertIn("启用", body)
        self.assertIn("停用", body)

        # 列表操作列精简为「编辑」与「删除」，移除行内启停 POST 表单
        self.assertIn(f'href="{reverse("management:user_edit", args=[self.normal.pk])}"', body)
        self.assertIn(f'href="{reverse("management:user_delete", args=[self.normal.pk])}"', body)
        self.assertNotIn('name="action" value="deactivate"', body)
        self.assertNotIn('name="action" value="activate"', body)
        self.assertIn("当前登录账号不可删除", body)

        ctx = response.context
        self.assertEqual(ctx["summary"]["total_count"], 5)
        self.assertEqual(ctx["summary"]["active_count"], 4)
        self.assertEqual(ctx["summary"]["inactive_count"], 1)
        self.assertEqual(ctx["summary"]["admin_count"], 2)

    def test_users_search_role_status_filter_and_pagination(self):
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

        # 按两档角色筛选
        admins_only = self.client.get(self.url, {"role": "admin"})
        self.assertEqual(admins_only.status_code, 200)
        self.assertEqual({r.username for r in admins_only.context["rows"]}, {"root-admin", "ops-staff"})

        normal_only = self.client.get(self.url, {"role": "normal", "q": "alice"})
        self.assertEqual(normal_only.status_code, 200)
        self.assertEqual([r.username for r in normal_only.context["rows"]], ["alice-traveler"])

        # 按状态筛选
        inactive_only = self.client.get(self.url, {"status": "inactive"})
        self.assertEqual(inactive_only.status_code, 200)
        self.assertEqual([r.username for r in inactive_only.context["rows"]], ["dormant-user"])

        # 组合筛选（关键字 + 角色 + 状态）无匹配时展示空态
        empty_resp = self.client.get(self.url, {"q": "alice", "role": "admin", "status": "inactive"})
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(len(empty_resp.context["rows"]), 0)
        self.assertIn("没有符合条件的用户账号", empty_resp.content.decode("utf-8"))

        # 分页保留筛选条件
        page1 = self.client.get(self.url, {"q": "batch-user", "role": "normal", "status": "active"})
        self.assertEqual(page1.status_code, 200)
        self.assertEqual(page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(page1.context["rows"]), 20)
        page1_body = page1.content.decode("utf-8")
        self.assertIn("q=batch-user", page1_body)
        self.assertIn("role=normal", page1_body)
        self.assertIn("status=active", page1_body)

        page2 = self.client.get(self.url, {"q": "batch-user", "role": "normal", "status": "active", "page": 2})
        self.assertEqual(page2.status_code, 200)
        self.assertEqual(len(page2.context["rows"]), 2)

    def test_create_user_normal_and_admin_with_new_password_rules(self):
        self.client.force_login(self.staff)
        get_resp = self.client.get(self.create_url)
        self.assertEqual(get_resp.status_code, 200)
        get_body = get_resp.content.decode("utf-8")
        self.assertIn("至少 6 位，且必须同时包含英文字母和数字", get_body)
        self.assertNotIn("email", get_body)
        self.assertNotIn("map_provider", get_body)

        # 创建普通用户（使用简化的 6 位字母+数字密码）
        resp_normal = self.client.post(
            self.create_url,
            {
                "username": "new-normal",
                "nickname": "小王",
                "password1": "a12345",
                "password2": "a12345",
                "role": "normal",
                "is_active": "on",
            },
            follow=True,
        )
        self.assertEqual(resp_normal.status_code, 200)
        created_normal = self.User.objects.get(username="new-normal")
        self.assertFalse(created_normal.is_staff)
        self.assertFalse(created_normal.is_superuser)
        self.assertTrue(created_normal.is_active)
        self.assertEqual(Profile.for_user(created_normal).nickname, "小王")
        normal_client = Client()
        self.assertTrue(normal_client.login(username="new-normal", password="a12345"))

        # 创建管理员：同时授予 is_staff=True 与 is_superuser=True，可访问 /manage/ 与 /admin/
        resp_admin = self.client.post(
            self.create_url,
            {
                "username": "new-admin",
                "nickname": "新管理员",
                "password1": "Abc123",
                "password2": "Abc123",
                "role": "admin",
                "is_active": "on",
            },
            follow=True,
        )
        self.assertEqual(resp_admin.status_code, 200)
        created_admin = self.User.objects.get(username="new-admin")
        self.assertTrue(created_admin.is_staff)
        self.assertTrue(created_admin.is_superuser)
        self.assertTrue(created_admin.is_active)
        admin_client = Client()
        self.assertTrue(admin_client.login(username="new-admin", password="Abc123"))
        self.assertEqual(admin_client.get(reverse("management:overview")).status_code, 200)
        self.assertEqual(admin_client.get(reverse("admin:index")).status_code, 200)

        # 非法输入与弱密码校验
        before_count = self.User.objects.count()
        bad_payloads = [
            {"username": "", "password1": "a12345", "password2": "a12345", "role": "normal"},
            {"username": "new-normal", "password1": "a12345", "password2": "a12345", "role": "normal"},
            {"username": "bad-pwd-1", "password1": "a12345", "password2": "b12345", "role": "normal"},
            {"username": "bad-pwd-2", "password1": "a1234", "password2": "a1234", "role": "normal"},
            {"username": "bad-pwd-3", "password1": "123456", "password2": "123456", "role": "normal"},
            {"username": "bad-pwd-4", "password1": "abcdef", "password2": "abcdef", "role": "normal"},
            {"username": "bad-role", "password1": "a12345", "password2": "a12345", "role": "superuser"},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                bad_resp = self.client.post(self.create_url, payload)
                self.assertEqual(bad_resp.status_code, 200)
                self.assertTrue(bad_resp.context["form_errors"])
        self.assertEqual(self.User.objects.count(), before_count)

    def test_edit_user_username_nickname_role_active_and_optional_password_reset(self):
        self.client.force_login(self.staff)
        edit_url = reverse("management:user_edit", args=[self.normal.pk])
        get_resp = self.client.get(edit_url)
        self.assertEqual(get_resp.status_code, 200)
        get_body = get_resp.content.decode("utf-8")
        self.assertIn(f"#{self.normal.pk}", get_body)
        self.assertIn("从未登录", get_body)
        self.assertIn("两框均留空则保持原密码不变", get_body)
        self.assertNotIn("email", get_body)
        self.assertNotIn("map_provider", get_body)

        # 密码留空时修改用户名、昵称、升权为管理员并保留原密码
        resp_promote = self.client.post(
            edit_url,
            {
                "username": "alice-renamed",
                "nickname": "爱丽丝改名",
                "role": "admin",
                "is_active": "on",
                "new_password1": "",
                "new_password2": "",
            },
            follow=True,
        )
        self.assertEqual(resp_promote.status_code, 200)
        self.normal.refresh_from_db()
        self.assertEqual(self.normal.username, "alice-renamed")
        self.assertEqual(Profile.for_user(self.normal).nickname, "爱丽丝改名")
        self.assertTrue(self.normal.is_staff)
        self.assertTrue(self.normal.is_superuser)
        self.assertTrue(self.normal.check_password(self.password))

        # 改用错误密码重置先拦截，不覆盖原数据
        bad_pwd_resp = self.client.post(
            edit_url,
            {
                "username": "alice-renamed",
                "nickname": "爱丽丝改名",
                "role": "admin",
                "is_active": "on",
                "new_password1": "123456",
                "new_password2": "123456",
            },
        )
        self.assertEqual(bad_pwd_resp.status_code, 200)
        self.assertTrue(bad_pwd_resp.context["form_errors"])
        self.normal.refresh_from_db()
        self.assertTrue(self.normal.check_password(self.password))

        # 降权为普通用户、停用并重置为新密码 Abc123
        resp_demote = self.client.post(
            edit_url,
            {
                "username": "alice-renamed",
                "nickname": "爱丽丝普通",
                "role": "normal",
                "new_password1": "Abc123",
                "new_password2": "Abc123",
            },
            follow=True,
        )
        self.assertEqual(resp_demote.status_code, 200)
        self.normal.refresh_from_db()
        self.assertFalse(self.normal.is_staff)
        self.assertFalse(self.normal.is_superuser)
        self.assertFalse(self.normal.is_active)
        self.assertTrue(self.normal.check_password("Abc123"))

        # 停用后无法登录；重新启用后可用新密码登录
        test_client = Client()
        self.assertFalse(test_client.login(username="alice-renamed", password="Abc123"))
        self.client.post(
            edit_url,
            {
                "username": "alice-renamed",
                "nickname": "爱丽丝普通",
                "role": "normal",
                "is_active": "on",
            },
        )
        self.assertTrue(test_client.login(username="alice-renamed", password="Abc123"))

        # 不允许改成他人已占用的用户名
        dup_resp = self.client.post(
            edit_url,
            {
                "username": "bob-noprofile",
                "nickname": "",
                "role": "normal",
                "is_active": "on",
            },
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertTrue(dup_resp.context["form_errors"])
        self.normal.refresh_from_db()
        self.assertEqual(self.normal.username, "alice-renamed")

        # 编辑自己（改昵称与密码）时保持当前登录态不掉线，且最近登录时间非空
        self.client.force_login(self.staff)
        self_edit_url = reverse("management:user_edit", args=[self.staff.pk])
        self_get = self.client.get(self_edit_url)
        self.assertNotIn("从未登录", self_get.content.decode("utf-8"))
        self_ok = self.client.post(
            self_edit_url,
            {
                "username": self.staff.username,
                "nickname": "运营管理员-更新",
                "role": "admin",
                "is_active": "on",
                "new_password1": "z98765",
                "new_password2": "z98765",
            },
            follow=True,
        )
        self.assertEqual(self_ok.status_code, 200)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.staff.pk)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password("z98765"))

    def test_self_lock_and_last_active_admin_guards_on_edit_and_delete(self):
        # 1. 管理员不能停用、降权或删除自己
        self.client.force_login(self.staff)
        self_edit_url = reverse("management:user_edit", args=[self.staff.pk])
        self_delete_url = reverse("management:user_delete", args=[self.staff.pk])

        self.assertFalse(self.client.get(self_delete_url).context["can_delete"])
        self_del_resp = self.client.post(self_delete_url)
        self.assertEqual(self_del_resp.status_code, 200)
        self.assertIn("不能删除当前登录的管理员账号自身", self_del_resp.content.decode("utf-8"))
        self.assertTrue(self.User.objects.filter(pk=self.staff.pk).exists())

        self_deactivate = self.client.post(
            self_edit_url,
            {"username": self.staff.username, "nickname": "", "role": "admin"},
        )
        self.assertEqual(self_deactivate.status_code, 200)
        self.assertTrue(self_deactivate.context["form_errors"])
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_active)

        self_demote = self.client.post(
            self_edit_url,
            {"username": self.staff.username, "nickname": "", "role": "normal", "is_active": "on"},
        )
        self.assertEqual(self_demote.status_code, 200)
        self.assertTrue(self_demote.context["form_errors"])
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_staff)

        # 2. 先创建一个已停用的管理员（不计入可用管理员），再移除另一个可用管理员使 root-admin 成为唯一可用管理员
        inactive_admin = self.User.objects.create_user(
            "dormant-admin", password=self.password, is_staff=True, is_superuser=True, is_active=False
        )
        # 现存可用管理员为 root-admin 与 ops-staff（共 2 位）；root-admin 登录并停用 ops-staff
        self.client.force_login(self.superuser)
        self.client.post(
            reverse("management:user_edit", args=[self.staff.pk]),
            {"username": self.staff.username, "nickname": "", "role": "admin"},
        )
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.is_active)

        # 此时只剩 root-admin 一位可用管理员；用新建的第二个可用管理员测试对最后一位可用管理员的跨账号保护
        # 先验证即便存在 dormant-admin，root-admin 自己仍受最后可用管理员与自身保护；
        # 再新增 second_admin，停用 root-admin 之外的所有管理员后用 second_admin 验证不可操作最后一个可用管理员
        second_admin = self.User.objects.create_user(
            "second-admin", password=self.password, is_staff=True, is_superuser=True, is_active=True
        )
        # root-admin 可被 second_admin 停用、降权或删除（因为还有 second_admin）
        self.client.force_login(second_admin)
        root_edit_url = reverse("management:user_edit", args=[self.superuser.pk])
        root_delete_url = reverse("management:user_delete", args=[self.superuser.pk])
        ok_demote = self.client.post(
            root_edit_url,
            {"username": self.superuser.username, "nickname": "", "role": "normal", "is_active": "on"},
            follow=True,
        )
        self.assertEqual(ok_demote.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertFalse(self.superuser.is_staff)
        self.assertFalse(self.superuser.is_superuser)

        # 把 root-admin 恢复为唯一与 second_admin 并存的可用管理员，然后登录 root-admin 并删除 second_admin
        self.client.post(
            root_edit_url,
            {"username": self.superuser.username, "nickname": "", "role": "admin", "is_active": "on"},
        )
        self.client.force_login(self.superuser)
        del_second = self.client.post(reverse("management:user_delete", args=[second_admin.pk]), follow=True)
        self.assertEqual(del_second.status_code, 200)
        self.assertFalse(self.User.objects.filter(pk=second_admin.pk).exists())

        # 验证已停用的管理员不影响可用管理员计数，且可被安全删除或启用
        self.assertEqual(
            self.client.get(reverse("management:user_delete", args=[inactive_admin.pk])).context["can_delete"],
            True,
        )

        # 3. 回到仅有 1 位可用管理员的场景，测试另一名已无实权场景通过服务层或直接编辑最后一个可用管理员被阻断
        # 注：当全站只剩 1 位可用管理员时，页面和原子服务均将其锁定
        from management import user_services

        ok_deact, msg_deact, _, errs_deact = user_services.update_user_from_form(
            actor=self.staff,
            target_user_id=self.superuser.pk,
            post_data={"username": self.superuser.username, "nickname": "", "role": "admin"},
        )
        self.assertFalse(ok_deact)
        self.assertIn("最后一个可用管理员", errs_deact[0])

        ok_dem, _, _, errs_dem = user_services.update_user_from_form(
            actor=self.staff,
            target_user_id=self.superuser.pk,
            post_data={"username": self.superuser.username, "nickname": "", "role": "normal", "is_active": "on"},
        )
        self.assertFalse(ok_dem)
        self.assertIn("最后一个可用管理员", errs_dem[0])

        ok_del, msg_del = user_services.delete_user_account(actor=self.staff, target_user_id=self.superuser.pk)
        self.assertFalse(ok_del)
        self.assertIn("最后一个可用管理员", msg_del)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        self.assertTrue(self.superuser.is_superuser)

    def test_delete_user_confirmation_and_full_cascade_cleanup_including_review_logs(self):
        # 构造一个含完整关联数据的目标管理员账号（同时存在另两位可用管理员，确保允许删除）
        target = self.User.objects.create_user(
            "full-cleanup-admin", password=self.password, is_staff=True, is_superuser=True, is_active=True
        )
        Profile.objects.create(user=target, nickname="待删管理员")

        origin = Place.objects.create(code="DEL-O1", name="删号测试起点", kind=PlaceKind.ORIGIN, is_synthetic=False)
        lodging = Place.objects.create(code="DEL-L1", name="删号测试住宿", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        spot = Place.objects.create(code="DEL-S1", name="绝密收藏景点_DELETE_SECRET", kind=PlaceKind.ATTRACTION, is_synthetic=False)

        CandidateEntry.objects.create(owner=target, place=spot, is_must_visit=True)
        multiday = MultiDayPlan.objects.create(
            owner=target,
            name="绝密跨日计划_DELETE_SECRET",
            start_date=date(2026, 11, 20),
            end_date=date(2026, 11, 21),
            origin=origin,
            lodging=lodging,
            budget_cents=20000,
            conditions={"days": 2},
            days=[{"day": 1}],
            catalog_revision=1,
        )
        trip = Trip.objects.create(
            owner=target,
            name="绝密私人行程_DELETE_SECRET",
            trip_date=date(2026, 11, 20),
            multiday=multiday,
        )
        cond = ConditionVersion.objects.create(
            trip=trip,
            version_no=1,
            origin=origin,
            trip_date=date(2026, 11, 20),
            depart_sod=32400,
            deadline_sod=64800,
            budget_cents=10000,
            candidate_codes=[spot.code],
        )
        plan = PlanVersion.objects.create(
            trip=trip,
            version_no=1,
            condition_version=cond,
            order=[spot.code],
        )
        preview = Preview.objects.create(
            trip=trip,
            condition_version=cond,
            order=[spot.code],
        )
        Trip.objects.filter(pk=trip.pk).update(current_condition=cond, adopted_plan=plan)
        search_run = SearchRun.objects.create(
            owner=target,
            trip=trip,
            condition_version=cond,
            plan_version=plan,
            preview=preview,
            request_key="del-search-1",
            status=SearchStatus.SUCCEEDED,
        )
        batch = AiBatch.objects.create(
            owner=target,
            trip=trip,
            kind=AiBatchKind.CLARIFY,
            condition_version=cond,
            search_run=search_run,
            request_key="del-batch-1",
        )
        AiCall.objects.create(batch=batch, stage="interpret", request_excerpt="绝密AI输入_DELETE_SECRET")
        ConditionPatch.objects.create(
            owner=target,
            trip=trip,
            batch=batch,
            base_condition_version=cond,
            applied_condition_version=cond,
            reply="绝密AI补丁_DELETE_SECRET",
        )
        GenerationRequest.objects.create(
            owner=target,
            trip=trip,
            ai_batch=batch,
            search_run=search_run,
            request_key="del-req-1",
            status=GenerationOutcome.PASSED,
        )
        IdempotencyRecord.objects.create(
            owner=target, scope="trip", key="del-idem-1", payload_hash="h", response_json={"ok": True}
        )
        TripVisit.objects.create(trip=trip, place=spot, result=VisitResult.COMPLETED)
        TripPayment.objects.create(trip=trip, place=spot, amount_cents=3500)
        TripRestFact.objects.create(trip=trip, start_sod=43200, end_sod=46800, kind=RestFactKind.DONE)
        TripDeviation.objects.create(trip=trip, kind="late", detail="晚到 10 分钟")
        Correction.objects.create(trip=trip, target="visit", field="leave_sod", reason="修正时间", revision=1)

        # 目标用户自己的公开路线与不可变公开版本，以及他人在该路线下的评论
        target_route = PublicRoute.objects.create(
            owner=target,
            source_trip=trip,
            source_plan=plan,
            title="待删用户的公开路线",
            author_nickname="待删管理员",
            status=PublicStatus.PUBLISHED,
        )
        target_version = PublicRouteVersion.objects.create(
            public_route=target_route,
            version_no=1,
            projection={"title": target_route.title},
            basis={"catalog_revision": 1},
        )
        target_route.latest_version = target_version
        target_route.save(update_fields=["latest_version"])
        PublicRouteComment.objects.create(public_route=target_route, author=self.normal, body="他人留下的评论")
        PublicRouteComment.objects.create(public_route=target_route, author=target, body="作者自己的回复")

        # 他人的公开路线：目标用户曾在上面评论，并作为管理员下架过该路线（留下 ReviewLog）
        other_route = PublicRoute.objects.create(
            owner=self.normal,
            title="普通用户的保留公开路线",
            author_nickname="爱丽丝",
            status=PublicStatus.HIDDEN,
        )
        other_version = PublicRouteVersion.objects.create(
            public_route=other_route,
            version_no=1,
            projection={"title": other_route.title},
            basis={"catalog_revision": 1},
        )
        other_route.latest_version = other_version
        other_route.save(update_fields=["latest_version"])
        PublicRouteComment.objects.create(public_route=other_route, author=target, body="待删管理员的评论")
        target_review = PlaceReview.objects.create(place=spot, author=target, body="待删管理员的景点评价")
        kept_other_review = PlaceReview.objects.create(place=spot, author=self.normal, body="普通用户的保留景点评价")
        review_log = ReviewLog.objects.create(
            actor=target,
            target_type="public_route",
            target_id=other_route.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason="违规推广需下架",
            before_status=PublicStatus.PUBLISHED,
            after_status=PublicStatus.HIDDEN,
        )
        place_review_log = ReviewLog.objects.create(
            actor=target,
            target_type="place_review",
            target_id=kept_other_review.pk,
            action=ReviewAction.HIDE_PLACE_REVIEW,
            reason="景点评价违规留痕",
            before_status=ReviewStatus.VISIBLE,
            after_status=ReviewStatus.HIDDEN,
        )

        self.client.force_login(self.staff)
        delete_url = reverse("management:user_delete", args=[target.pk])

        # GET 确认页不泄露任何私人行程/AI对话内容
        get_resp = self.client.get(delete_url)
        self.assertEqual(get_resp.status_code, 200)
        get_body = get_resp.content.decode("utf-8")
        self.assertIn("full-cleanup-admin", get_body)
        self.assertIn("待删管理员", get_body)
        self.assertIn("永久删除", get_body)
        self.assertNotIn("DELETE_SECRET", get_body)

        # POST 物理级联删除（绝不 500）
        post_resp = self.client.post(delete_url, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertIn("已永久删除用户账号「full-cleanup-admin」", post_resp.content.decode("utf-8"))

        # 目标账号及其全部私人与公开关联数据已清空
        self.assertFalse(self.User.objects.filter(pk=target.pk).exists())
        self.assertFalse(Profile.objects.filter(user_id=target.pk).exists())
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())
        self.assertFalse(MultiDayPlan.objects.filter(pk=multiday.pk).exists())
        self.assertFalse(ConditionVersion.objects.filter(pk=cond.pk).exists())
        self.assertFalse(PlanVersion.objects.filter(pk=plan.pk).exists())
        self.assertFalse(Preview.objects.filter(pk=preview.pk).exists())
        self.assertFalse(SearchRun.objects.filter(pk=search_run.pk).exists())
        self.assertFalse(AiBatch.objects.filter(pk=batch.pk).exists())
        self.assertFalse(ConditionPatch.objects.filter(owner_id=target.pk).exists())
        self.assertFalse(GenerationRequest.objects.filter(owner_id=target.pk).exists())
        self.assertFalse(CandidateEntry.objects.filter(owner_id=target.pk).exists())
        self.assertFalse(IdempotencyRecord.objects.filter(owner_id=target.pk).exists())
        self.assertFalse(PublicRoute.objects.filter(pk=target_route.pk).exists())
        self.assertFalse(PublicRouteVersion.objects.filter(pk=target_version.pk).exists())
        self.assertFalse(PublicRouteComment.objects.filter(author_id=target.pk).exists())
        self.assertFalse(PlaceReview.objects.filter(pk=target_review.pk).exists())
        self.assertTrue(PlaceReview.objects.filter(pk=kept_other_review.pk).exists())

        # 他人公开路线继续保留，且目标管理员的 ReviewLog 保留理由与时间（仅 actor 置空）
        self.assertTrue(PublicRoute.objects.filter(pk=other_route.pk).exists())
        review_log.refresh_from_db()
        self.assertIsNone(review_log.actor)
        self.assertEqual(review_log.reason, "违规推广需下架")
        self.assertEqual(review_log.action, ReviewAction.TAKEDOWN_ROUTE)
        place_review_log.refresh_from_db()
        self.assertIsNone(place_review_log.actor)
        self.assertEqual(place_review_log.reason, "景点评价违规留痕")
        self.assertEqual(place_review_log.action, ReviewAction.HIDE_PLACE_REVIEW)

        # 正常业务路径下 PublicRouteVersion 的不可变删除约束依然生效
        with self.assertRaises(ValidationError):
            PublicRouteVersion.objects.filter(pk=other_version.pk).delete()
        with self.assertRaises(ValidationError):
            other_version.delete()

    def test_permission_isolation_across_user_crud_routes(self):
        edit_url = reverse("management:user_edit", args=[self.no_profile_user.pk])
        delete_url = reverse("management:user_delete", args=[self.no_profile_user.pk])

        for actor in (None, self.normal, self.inactive_user):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            for target_url in (self.url, self.create_url, edit_url, delete_url):
                get_resp = self.client.get(target_url)
                self.assertIn(get_resp.status_code, (302, 403))
                post_resp = self.client.post(
                    target_url,
                    {
                        "username": "hijacked",
                        "password1": "a12345",
                        "password2": "a12345",
                        "role": "admin",
                    },
                )
                self.assertIn(post_resp.status_code, (302, 403))
        self.no_profile_user.refresh_from_db()
        self.assertEqual(self.no_profile_user.username, "bob-noprofile")
        self.assertTrue(self.no_profile_user.is_active)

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
        for target_url in (
            self.url,
            reverse("management:user_edit", args=[self.normal.pk]),
            reverse("management:user_delete", args=[self.normal.pk]),
            f"{reverse('management:user_batch_delete')}?user_ids={self.normal.pk}&user_ids={self.no_profile_user.pk}",
        ):
            response = self.client.get(target_url)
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

    def test_batch_delete_confirmation_cascade_guards_and_permissions(self):
        batch_url = reverse("management:user_batch_delete")

        # 权限隔离：未登录与普通用户无法访问批量删除页
        for actor in (None, self.normal, self.inactive_user):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            self.assertIn(self.client.get(f"{batch_url}?user_ids={self.no_profile_user.pk}").status_code, (302, 403))
            self.assertIn(self.client.post(batch_url, {"user_ids": [str(self.no_profile_user.pk)]}).status_code, (302, 403))
        self.assertTrue(self.User.objects.filter(pk=self.no_profile_user.pk).exists())

        # 管理员未勾选直接访问 GET 跳回列表并提示
        self.client.force_login(self.staff)
        empty_get = self.client.get(batch_url, follow=True)
        self.assertEqual(empty_get.redirect_chain[-1][0], self.url)
        self.assertIn("请先勾选至少一个要删除的用户账号", empty_get.content.decode("utf-8"))

        # 构造一位携带行程/公开路线/评论/景点评价/审核日志的待删管理员与普通用户一并批量删除
        extra_admin = self.User.objects.create_user(
            "batch-del-admin", password=self.password, is_staff=True, is_superuser=True, is_active=True
        )
        batch_spot = Place.objects.create(code="BATCH-REV-S1", name="批量删号测试景点", kind=PlaceKind.ATTRACTION, is_synthetic=False)
        batch_review_normal = PlaceReview.objects.create(place=batch_spot, author=self.normal, body="批量删号普通用户评价")
        batch_review_admin = PlaceReview.objects.create(place=batch_spot, author=extra_admin, body="批量删号管理员评价")
        batch_review_kept = PlaceReview.objects.create(place=batch_spot, author=self.no_profile_user, body="未删用户保留评价")
        trip = Trip.objects.create(owner=self.normal, name="批量删号行程", trip_date=date(2026, 11, 22))
        route = PublicRoute.objects.create(owner=extra_admin, title="批量删号公开路线", status=PublicStatus.PUBLISHED)
        ver = PublicRouteVersion.objects.create(
            public_route=route, version_no=1, projection={"title": route.title}, basis={"catalog_revision": 1}
        )
        route.latest_version = ver
        route.save(update_fields=["latest_version"])
        log = ReviewLog.objects.create(
            actor=extra_admin,
            target_type="public_route",
            target_id=route.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason="批量删除前留痕",
            before_status=PublicStatus.PUBLISHED,
            after_status=PublicStatus.HIDDEN,
        )

        # 防自锁原子回滚：勾选列表包含当前账号时整批拒绝，一个都不删
        blocked_self = self.client.post(
            batch_url,
            {"user_ids": [str(self.normal.pk), str(self.staff.pk)]},
        )
        self.assertEqual(blocked_self.status_code, 200)
        self.assertIn("不能删除当前登录的管理员账号自身", blocked_self.content.decode("utf-8"))
        self.assertTrue(self.User.objects.filter(pk=self.normal.pk).exists())
        self.assertTrue(self.User.objects.filter(pk=self.staff.pk).exists())

        # 包含最后所有可用管理员的原子拦截（服务层验证）
        from management import user_services

        ok_all_admins, msg_all_admins = user_services.delete_users_batch(
            actor=self.normal,
            raw_user_ids=[self.superuser.pk, self.staff.pk, extra_admin.pk],
        )
        self.assertFalse(ok_all_admins)
        self.assertIn("最后一个可用管理员", msg_all_admins)
        self.assertTrue(self.User.objects.filter(pk=extra_admin.pk).exists())

        # 打开确认页预览并提交合法批量删除（normal + inactive_user + extra_admin）
        target_ids = [self.normal.pk, self.inactive_user.pk, extra_admin.pk]
        query = "&".join(f"user_ids={uid}" for uid in target_ids)
        preview_resp = self.client.get(f"{batch_url}?{query}")
        self.assertEqual(preview_resp.status_code, 200)
        preview_body = preview_resp.content.decode("utf-8")
        for uname in ("alice-traveler", "dormant-user", "batch-del-admin"):
            self.assertIn(uname, preview_body)

        confirm_resp = self.client.post(
            batch_url,
            {"user_ids": [str(uid) for uid in target_ids]},
            follow=True,
        )
        self.assertEqual(confirm_resp.status_code, 200)
        self.assertIn("已永久删除 3 个用户账号", confirm_resp.content.decode("utf-8"))

        for uid in target_ids:
            self.assertFalse(self.User.objects.filter(pk=uid).exists())
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())
        self.assertFalse(PublicRoute.objects.filter(pk=route.pk).exists())
        self.assertFalse(PublicRouteVersion.objects.filter(pk=ver.pk).exists())
        self.assertFalse(PlaceReview.objects.filter(pk__in=[batch_review_normal.pk, batch_review_admin.pk]).exists())
        self.assertTrue(PlaceReview.objects.filter(pk=batch_review_kept.pk).exists())
        log.refresh_from_db()
        self.assertIsNone(log.actor)
        self.assertEqual(log.reason, "批量删除前留痕")

        # 未勾选删除的其他账号仍保留
        self.assertTrue(self.User.objects.filter(pk=self.no_profile_user.pk).exists())
        self.assertTrue(self.User.objects.filter(pk=self.staff.pk).exists())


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
        self.other_staff = User.objects.create_user("mod-other-reviewer", password=self.password, is_staff=True)
        self.routes_url = reverse("management:routes")
        self.comments_url = reverse("management:comments")
        self.legacy_url = reverse("management:moderation")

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
        self.withdrawn_route = PublicRoute.objects.create(
            owner=self.author,
            title="作者已撤回路线",
            author_nickname="漫游作者",
            status=PublicStatus.WITHDRAWN,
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

    def test_routes_and_comments_pages_filters_pagination_and_no_log_drawer(self):
        self.client.force_login(self.staff)

        # 公开路线独立页
        routes_resp = self.client.get(self.routes_url)
        self.assertEqual(routes_resp.status_code, 200)
        routes_body = routes_resp.content.decode("utf-8")
        self.assertIn("公开路线", routes_body)
        self.assertIn("橘子洲岳麓山经典一日游", routes_body)
        self.assertIn("漫游作者", routes_body)
        self.assertIn("下架路线", routes_body)
        self.assertNotIn("这条路线节奏很舒服", routes_body)
        self.assertNotIn("moderationLogsDrawer", routes_body)
        self.assertNotIn("审核日志", routes_body)
        self.assertNotIn("manage-places-tabs", routes_body)

        # 用户评论独立页：每条可见评论仅保留 1 个理由输入框 + 1 个「隐藏评论」按钮，移除「逻辑删除评论」
        comments_resp = self.client.get(self.comments_url)
        self.assertEqual(comments_resp.status_code, 200)
        comments_body = comments_resp.content.decode("utf-8")
        self.assertIn("这条路线节奏很舒服", comments_body)
        self.assertIn("热心游客", comments_body)
        self.assertIn("隐藏评论", comments_body)
        self.assertNotIn("逻辑删除评论", comments_body)
        self.assertNotIn("delete_comment", comments_body)
        self.assertNotIn("moderationLogsDrawer", comments_body)
        self.assertNotIn("审核日志", comments_body)
        self.assertNotIn("manage-places-tabs", comments_body)
        self.assertEqual(comments_body.count('name="reason"'), 1)
        self.assertEqual(comments_body.count('value="hide_comment"'), 1)

        # 状态筛选与关键字搜索
        only_hidden = self.client.get(self.routes_url, {"status": PublicStatus.HIDDEN})
        self.assertEqual([r.id for r in only_hidden.context["rows"]], [self.hidden_route.pk])

        search_route = self.client.get(self.routes_url, {"q": "橘子洲"})
        self.assertEqual([r.id for r in search_route.context["rows"]], [self.route.pk])

        search_comment = self.client.get(self.comments_url, {"q": "推广"})
        self.assertEqual([r.id for r in search_comment.context["rows"]], [self.hidden_comment.pk])

        # 评论分页保留筛选条件（不附带 tab 参数）
        for idx in range(21):
            PublicRouteComment.objects.create(
                public_route=self.route,
                author=self.commenter,
                body=f"分页评论条目-{idx:02d}",
                status=CommentStatus.VISIBLE,
            )
        page1 = self.client.get(self.comments_url, {"q": "分页评论条目"})
        self.assertEqual(page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(page1.context["rows"]), 20)
        page1_body = page1.content.decode("utf-8")
        self.assertIn("q=%E5%88%86%E9%A1%B5%E8%AF%84%E8%AE%BA%E6%9D%A1%E7%9B%AE", page1_body)
        self.assertNotIn("tab=comments", page1_body)

        page2 = self.client.get(self.comments_url, {"q": "分页评论条目", "page": 2})
        self.assertEqual(len(page2.context["rows"]), 1)

        # 公开路线分页保留筛选条件
        for idx in range(21):
            PublicRoute.objects.create(
                owner=self.author,
                title=f"分页路线条目-{idx:02d}",
                author_nickname="漫游作者",
                status=PublicStatus.PUBLISHED,
            )
        r_page1 = self.client.get(self.routes_url, {"q": "分页路线条目"})
        self.assertEqual(r_page1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(r_page1.context["rows"]), 20)
        r_page2 = self.client.get(self.routes_url, {"q": "分页路线条目", "page": 2})
        self.assertEqual(len(r_page2.context["rows"]), 1)

    def test_legacy_moderation_redirect_preserves_target_and_filters(self):
        self.client.force_login(self.staff)

        cases = (
            ({}, self.routes_url),
            ({"tab": "routes"}, self.routes_url),
            ({"tab": "unknown", "q": "橘子洲"}, f"{self.routes_url}?q=%E6%A9%98%E5%AD%90%E6%B4%B2"),
            (
                {"status": PublicStatus.HIDDEN, "q": "测试", "page": "2"},
                f"{self.routes_url}?status=hidden&q=%E6%B5%8B%E8%AF%95&page=2",
            ),
            ({"tab": "comments"}, self.comments_url),
            (
                {"tab": "comments", "status": CommentStatus.HIDDEN, "q": "推广", "page": "2"},
                f"{self.comments_url}?status=hidden&q=%E6%8E%A8%E5%B9%BF&page=2",
            ),
            # 跨页签非法状态会被清洗，其余筛选保留
            (
                {"tab": "comments", "status": PublicStatus.PUBLISHED, "q": "热心"},
                f"{self.comments_url}?q=%E7%83%AD%E5%BF%83",
            ),
        )
        for params, expected_location in cases:
            with self.subTest(params=params):
                resp = self.client.get(self.legacy_url, params)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp["Location"], expected_location)

    def test_reason_length_validation_empty_rejection_and_unsupported_actions(self):
        self.client.force_login(self.staff)
        before_rev = self.route.revision
        before_comment_rev = self.comment.revision

        # 空理由 / 纯空白被拒绝，不写日志不改状态
        for bad_reason in ("", "   "):
            resp = self.client.post(
                self.routes_url,
                {
                    "action": "takedown_route",
                    "target_id": self.route.pk,
                    "reason": bad_reason,
                },
                follow=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("请填写下架理由", resp.content.decode("utf-8"))

            c_resp = self.client.post(
                self.comments_url,
                {
                    "action": "hide_comment",
                    "target_id": self.comment.pk,
                    "reason": bad_reason,
                },
                follow=True,
            )
            self.assertEqual(c_resp.status_code, 200)
            self.assertIn("请填写处理理由", c_resp.content.decode("utf-8"))

        # 超过 200 字被拒绝，不截断、不改状态、不写日志
        too_long = "违" * 201
        for url, action, target_id in (
            (self.routes_url, "takedown_route", self.route.pk),
            (self.comments_url, "hide_comment", self.comment.pk),
        ):
            with self.subTest(url=url, action=action):
                resp = self.client.post(
                    url,
                    {"action": action, "target_id": target_id, "reason": too_long},
                    follow=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("处理理由最多填写 200 个字", resp.content.decode("utf-8"))

        # /manage/comments/ 已精简掉 delete_comment，且两个板块不能跨板块提交动作
        for url, action, target_id in (
            (self.comments_url, "delete_comment", self.comment.pk),
            (self.comments_url, "takedown_route", self.route.pk),
            (self.routes_url, "hide_comment", self.comment.pk),
        ):
            with self.subTest(rejected_action=action, url=url):
                resp = self.client.post(
                    url,
                    {"action": action, "target_id": target_id, "reason": "尝试越界操作"},
                    follow=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("不支持的审核操作", resp.content.decode("utf-8"))

        self.route.refresh_from_db()
        self.comment.refresh_from_db()
        self.assertEqual(self.route.status, PublicStatus.PUBLISHED)
        self.assertEqual(self.route.revision, before_rev)
        self.assertEqual(self.comment.status, CommentStatus.VISIBLE)
        self.assertEqual(self.comment.revision, before_comment_rev)
        self.assertEqual(ReviewLog.objects.count(), 0)

        # 恰好 200 字允许提交并完整写入 ReviewLog，且提示文案不含「审核日志」
        exact_200 = "规" * 200
        ok_resp = self.client.post(
            self.comments_url,
            {"action": "hide_comment", "target_id": self.comment.pk, "reason": exact_200},
            follow=True,
        )
        self.assertEqual(ok_resp.status_code, 200)
        ok_body = ok_resp.content.decode("utf-8")
        self.assertIn("已记录处理理由与时间", ok_body)
        self.assertNotIn("审核日志", ok_body)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, CommentStatus.HIDDEN)
        log = ReviewLog.objects.get(target_type="comment", target_id=self.comment.pk)
        self.assertEqual(log.reason, exact_200)

    def test_takedown_route_writes_review_log_and_displays_inline_trace_without_actor(self):
        from sharing import services as sharing_services

        # 构造一条已有历史审核记录但当前为「已撤回」与「已删除」的路线，验证非下架状态不展示行内处理理由
        ReviewLog.objects.create(
            actor=self.other_staff,
            target_type="public_route",
            target_id=self.withdrawn_route.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason="不应在已撤回状态展示的旧理由",
            before_status=PublicStatus.PUBLISHED,
            after_status=PublicStatus.HIDDEN,
        )
        # 为 hidden_route 写入两条记录，验证只展示最新一条且不展示操作人
        older_log = ReviewLog.objects.create(
            actor=self.other_staff,
            target_type="public_route",
            target_id=self.hidden_route.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason="旧的下架理由",
            before_status=PublicStatus.PUBLISHED,
            after_status=PublicStatus.HIDDEN,
        )
        ReviewLog.objects.filter(pk=older_log.pk).update(created_at=timezone.now() - timedelta(days=2))
        latest_log = ReviewLog.objects.create(
            actor=self.other_staff,
            target_type="public_route",
            target_id=self.hidden_route.pk,
            action=ReviewAction.TAKEDOWN_ROUTE,
            reason="最新的违规引流理由",
            before_status=PublicStatus.HIDDEN,
            after_status=PublicStatus.HIDDEN,
        )

        self.client.force_login(self.staff)
        before_title = self.route.title
        before_summary = self.route.summary
        before_versions_count = self.route.versions.count()

        resp = self.client.post(
            self.routes_url,
            {
                "action": "takedown_route",
                "target_id": self.route.pk,
                "reason": "  包含广告引流链接  ",
                "q": "橘子洲",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.redirect_chain[-1][0], f"{self.routes_url}?q=%E6%A9%98%E5%AD%90%E6%B4%B2")
        body = resp.content.decode("utf-8")
        self.assertIn("已下架公开路线「橘子洲岳麓山经典一日游」", body)
        self.assertIn("已记录处理理由与时间", body)
        self.assertNotIn("审核日志", body)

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

        # 公开路线全量列表中：被下架路线行内展示最新处理理由与时间，不展示操作人；已撤回/已删除不展示
        full_page = self.client.get(self.routes_url)
        full_body = full_page.content.decode("utf-8")
        expected_time = timezone.localtime(log.created_at).strftime("%Y-%m-%d %H:%M")
        latest_hidden_time = timezone.localtime(latest_log.created_at).strftime("%Y-%m-%d %H:%M")
        self.assertIn("处理理由：包含广告引流链接", full_body)
        self.assertIn(f"处理时间：{expected_time}", full_body)
        self.assertIn("处理理由：最新的违规引流理由", full_body)
        self.assertIn(f"处理时间：{latest_hidden_time}", full_body)
        self.assertNotIn("旧的下架理由", full_body)
        self.assertNotIn("不应在已撤回状态展示的旧理由", full_body)
        self.assertNotIn(self.other_staff.username, full_body)
        table_match = re.search(r"<table\b.*?</table>", full_body, flags=re.S)
        self.assertIsNotNone(table_match)
        self.assertNotIn(self.staff.username, table_match.group(0))

        # 公开详情不可再访问
        self.assertEqual(self.client.get(reverse("sharing:public_detail", args=[self.route.pk])).status_code, 404)

        # 重复下架已下架路线与下架已删除路线均被拦截，不产生多余日志
        before_count = ReviewLog.objects.count()
        repeat_resp = self.client.post(
            self.routes_url,
            {"action": "takedown_route", "target_id": self.route.pk, "reason": "重复下架"},
            follow=True,
        )
        self.assertIn("已是下架状态", repeat_resp.content.decode("utf-8"))
        deleted_resp = self.client.post(
            self.routes_url,
            {"action": "takedown_route", "target_id": self.deleted_route.pk, "reason": "尝试下架已删除"},
            follow=True,
        )
        self.assertIn("已删除的公开路线不能再下架", deleted_resp.content.decode("utf-8"))
        self.assertEqual(ReviewLog.objects.count(), before_count)

    def test_hide_comment_and_deleted_comment_inline_trace_rules(self):
        from sharing import services as sharing_services

        # 1. 作者自行删除的评论（无管理员处理记录）不应展示处理理由或时间
        author_deleted = PublicRouteComment.objects.create(
            public_route=self.route,
            author=self.commenter,
            body="作者自己删掉的评论",
            status=CommentStatus.VISIBLE,
        )
        sharing_services.delete_comment(
            user=self.commenter,
            comment=author_deleted,
            request_key="author-self-delete",
        )

        # 2. 存在管理员处理记录的已删除评论（例如经底层 /admin/ 或服务逻辑删除）应展示处理理由与时间，不展示操作人
        admin_deleted = PublicRouteComment.objects.create(
            public_route=self.route,
            author=self.commenter,
            body="管理员标记删除的违规评论",
            status=CommentStatus.VISIBLE,
        )
        sharing_services.review_hide_comment(
            actor=self.other_staff,
            comment=admin_deleted,
            reason="管理员标记违规删除",
            delete=True,
        )

        self.client.force_login(self.staff)
        original_body = self.comment.body

        # 3. 隐藏可见评论
        hide_resp = self.client.post(
            self.comments_url,
            {
                "action": "hide_comment",
                "target_id": self.comment.pk,
                "reason": "言语不文明",
            },
            follow=True,
        )
        self.assertEqual(hide_resp.status_code, 200)
        self.assertEqual(hide_resp.redirect_chain[-1][0], self.comments_url)
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, CommentStatus.HIDDEN)
        self.assertEqual(self.comment.hidden_reason, "言语不文明")
        self.assertEqual(self.comment.body, original_body)

        hide_log = ReviewLog.objects.get(target_type="comment", target_id=self.comment.pk, action=ReviewAction.HIDE_COMMENT)
        self.assertEqual((hide_log.before_status, hide_log.after_status), (CommentStatus.VISIBLE, CommentStatus.HIDDEN))
        self.assertEqual(hide_log.reason, "言语不文明")

        body_html = hide_resp.content.decode("utf-8")
        self.assertIn("已记录处理理由与时间", body_html)
        self.assertNotIn("审核日志", body_html)

        # 验证行内留痕展示规则与无操作人、无逻辑删除按钮
        hide_time = timezone.localtime(hide_log.created_at).strftime("%Y-%m-%d %H:%M")
        admin_del_log = ReviewLog.objects.get(target_type="comment", target_id=admin_deleted.pk)
        admin_del_time = timezone.localtime(admin_del_log.created_at).strftime("%Y-%m-%d %H:%M")
        self.assertIn("处理理由：言语不文明", body_html)
        self.assertIn(f"处理时间：{hide_time}", body_html)
        self.assertIn("处理理由：管理员标记违规删除", body_html)
        self.assertIn(f"处理时间：{admin_del_time}", body_html)
        self.assertNotIn(self.other_staff.username, body_html)
        table_match = re.search(r"<table\b.*?</table>", body_html, flags=re.S)
        self.assertIsNotNone(table_match)
        self.assertNotIn(self.staff.username, table_match.group(0))
        self.assertNotIn("逻辑删除评论", body_html)

        # 作者自行删除的行内不应出现处理理由/时间
        author_row_match = re.search(r"作者自己删掉的评论.*?</tr>", body_html, flags=re.S)
        self.assertIsNotNone(author_row_match)
        self.assertNotIn("处理理由：", author_row_match.group(0))
        self.assertNotIn("处理时间：", author_row_match.group(0))

        # 已隐藏评论不再显示「隐藏评论」操作表单，重复提交被拦截
        repeat_hide = self.client.post(
            self.comments_url,
            {"action": "hide_comment", "target_id": self.comment.pk, "reason": "重复隐藏"},
            follow=True,
        )
        self.assertIn("已是隐藏状态", repeat_hide.content.decode("utf-8"))

    def test_permission_isolation_and_privacy_boundary(self):
        # 未登录、普通用户、停用员工均无法访问或提交审核动作
        for actor in (None, self.author, self.inactive_staff):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            for url in (self.routes_url, self.comments_url, self.legacy_url):
                get_resp = self.client.get(url)
                self.assertIn(get_resp.status_code, (302, 403))
            post_route = self.client.post(
                self.routes_url,
                {"action": "takedown_route", "target_id": self.route.pk, "reason": "越权下架"},
            )
            self.assertIn(post_route.status_code, (302, 403))
            post_comment = self.client.post(
                self.comments_url,
                {"action": "hide_comment", "target_id": self.comment.pk, "reason": "越权隐藏"},
            )
            self.assertIn(post_comment.status_code, (302, 403))

        self.route.refresh_from_db()
        self.comment.refresh_from_db()
        self.assertEqual(self.route.status, PublicStatus.PUBLISHED)
        self.assertEqual(self.comment.status, CommentStatus.VISIBLE)
        self.assertEqual(ReviewLog.objects.count(), 0)

        # 构造私人对话与执行记录，确认两个独立板块均不泄漏私人内容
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
        for url in (self.routes_url, self.comments_url):
            page = self.client.get(url)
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

    def test_place_reviews_tab_search_filter_pagination_and_default_tab_compat(self):
        spot_a = Place.objects.create(
            code="MOD-REV-A",
            name="岳麓书院",
            kind=PlaceKind.ATTRACTION,
            is_synthetic=False,
            is_enabled=True,
            planning_allowed=True,
            verification_status=VerificationStatus.VERIFIED,
        )
        spot_b = Place.objects.create(
            code="MOD-REV-B",
            name="橘子洲头",
            kind=PlaceKind.ATTRACTION,
            is_synthetic=False,
            is_enabled=True,
            planning_allowed=True,
            verification_status=VerificationStatus.VERIFIED,
        )
        visible_rev = PlaceReview.objects.create(
            place=spot_a,
            author=self.commenter,
            body="书院古树参天，文化氛围很浓。",
            status=ReviewStatus.VISIBLE,
        )
        hidden_rev = PlaceReview.objects.create(
            place=spot_b,
            author=self.author,
            body="带有推广二维码的评价",
            status=ReviewStatus.HIDDEN,
            hidden_reason="包含推广信息",
        )
        deleted_rev = PlaceReview.objects.create(
            place=spot_a,
            author=self.commenter,
            body="作者自己删掉的景点评价",
            status=ReviewStatus.DELETED,
        )

        self.client.force_login(self.staff)

        # 默认进入 /manage/comments/ 仍激活「公开路线评论」且不混入景点评价
        default_resp = self.client.get(self.comments_url)
        self.assertEqual(default_resp.status_code, 200)
        self.assertFalse(default_resp.context["is_place_reviews_tab"])
        default_html = default_resp.content.decode("utf-8")
        self.assertIn("公开路线评论", default_html)
        self.assertIn("景点评价", default_html)
        self.assertIn("tab=place_reviews", default_html)
        self.assertNotIn("书院古树参天", default_html)
        self.assertIn("这条路线节奏很舒服", default_html)

        # 切换到「景点评价」标签：展示全部 3 条，支持按正文/景点名称/作者昵称/用户名搜索及状态筛选
        tab_resp = self.client.get(self.comments_url, {"tab": "place_reviews"})
        self.assertEqual(tab_resp.status_code, 200)
        self.assertTrue(tab_resp.context["is_place_reviews_tab"])
        tab_html = tab_resp.content.decode("utf-8")
        self.assertIn("书院古树参天", tab_html)
        self.assertIn("岳麓书院", tab_html)
        self.assertIn("橘子洲头", tab_html)
        self.assertIn("隐藏评价", tab_html)

        self.assertEqual(
            [r.id for r in self.client.get(self.comments_url, {"tab": "place_reviews", "q": "橘子洲"}).context["rows"]],
            [hidden_rev.pk],
        )
        self.assertEqual(
            [r.id for r in self.client.get(self.comments_url, {"tab": "place_reviews", "q": "漫游作者"}).context["rows"]],
            [hidden_rev.pk],
        )
        self.assertEqual(
            [r.id for r in self.client.get(self.comments_url, {"tab": "place_reviews", "q": "mod-author"}).context["rows"]],
            [hidden_rev.pk],
        )
        self.assertEqual(
            [
                r.id
                for r in self.client.get(
                    self.comments_url, {"tab": "place_reviews", "status": ReviewStatus.DELETED}
                ).context["rows"]
            ],
            [deleted_rev.pk],
        )
        self.assertEqual(
            [
                r.id
                for r in self.client.get(
                    self.comments_url, {"tab": "place_reviews", "status": ReviewStatus.VISIBLE}
                ).context["rows"]
            ],
            [visible_rev.pk],
        )

        # 分页：每页 20 条，保留 tab=place_reviews 与筛选参数
        for idx in range(21):
            PlaceReview.objects.create(
                place=spot_a,
                author=self.commenter,
                body=f"景点评价分页条目-{idx:02d}",
                status=ReviewStatus.VISIBLE,
            )
        p1 = self.client.get(self.comments_url, {"tab": "place_reviews", "q": "景点评价分页条目"})
        self.assertEqual(p1.context["page_obj"].paginator.num_pages, 2)
        self.assertEqual(len(p1.context["rows"]), 20)
        p1_html = p1.content.decode("utf-8")
        self.assertIn("tab=place_reviews", p1_html)
        self.assertIn("q=%E6%99%AF%E7%82%B9%E8%AF%84%E4%BB%B7%E5%88%86%E9%A1%B5%E6%9D%A1%E7%9B%AE", p1_html)

        p2 = self.client.get(self.comments_url, {"tab": "place_reviews", "q": "景点评价分页条目", "page": 2})
        self.assertEqual(len(p2.context["rows"]), 1)

    def test_hide_place_review_writes_review_log_validation_and_cross_tab_guards(self):
        spot = Place.objects.create(
            code="MOD-REV-C",
            name="湖南博物院",
            kind=PlaceKind.ATTRACTION,
            is_synthetic=False,
            is_enabled=True,
            planning_allowed=True,
            verification_status=VerificationStatus.VERIFIED,
        )
        review = PlaceReview.objects.create(
            place=spot,
            author=self.commenter,
            body="原始景点评价正文内容",
            status=ReviewStatus.VISIBLE,
        )
        deleted_review = PlaceReview.objects.create(
            place=spot,
            author=self.commenter,
            body="已删除景点评价",
            status=ReviewStatus.DELETED,
        )

        # 权限隔离：未登录、普通用户、停用员工不能访问或提交 hide_place_review
        for actor in (None, self.author, self.inactive_staff):
            if actor is None:
                self.client.logout()
            else:
                self.client.force_login(actor)
            self.assertIn(self.client.get(self.comments_url, {"tab": "place_reviews"}).status_code, (302, 403))
            self.assertIn(
                self.client.post(
                    self.comments_url,
                    {"tab": "place_reviews", "action": "hide_place_review", "target_id": review.pk, "reason": "越权"},
                ).status_code,
                (302, 403),
            )
        review.refresh_from_db()
        self.assertEqual(review.status, ReviewStatus.VISIBLE)
        self.assertEqual(ReviewLog.objects.count(), 0)

        self.client.force_login(self.staff)

        # 空理由、纯空白、超 200 字拒绝
        for bad_reason in ("", "   ", "违" * 201):
            resp = self.client.post(
                self.comments_url,
                {
                    "tab": "place_reviews",
                    "action": "hide_place_review",
                    "target_id": review.pk,
                    "reason": bad_reason,
                },
                follow=True,
            )
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertTrue("请填写处理理由" in html or "处理理由最多填写 200 个字" in html)

        # 跨标签错误动作被拦截
        cross_resp_1 = self.client.post(
            self.comments_url,
            {
                "tab": "place_reviews",
                "action": "hide_comment",
                "target_id": review.pk,
                "reason": "跨标签错误",
            },
            follow=True,
        )
        self.assertIn("不支持的审核操作", cross_resp_1.content.decode("utf-8"))
        cross_resp_2 = self.client.post(
            self.comments_url,
            {
                "action": "hide_place_review",
                "target_id": review.pk,
                "reason": "跨标签错误",
            },
            follow=True,
        )
        self.assertIn("不支持的审核操作", cross_resp_2.content.decode("utf-8"))
        self.assertEqual(ReviewLog.objects.count(), 0)

        # 恰好 200 字理由成功隐藏，写入 ReviewLog 并行内展示理由与时间（不展示操作人）
        exact_200 = "规" * 200
        ok_resp = self.client.post(
            self.comments_url,
            {
                "tab": "place_reviews",
                "action": "hide_place_review",
                "target_id": review.pk,
                "reason": exact_200,
                "status": "all",
                "q": "博物院",
            },
            follow=True,
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertIn("tab=place_reviews", ok_resp.redirect_chain[-1][0])
        review.refresh_from_db()
        self.assertEqual(review.status, ReviewStatus.HIDDEN)
        self.assertEqual(review.hidden_reason, exact_200)
        self.assertEqual(review.body, "原始景点评价正文内容")
        self.assertEqual(review.revision, 1)

        log = ReviewLog.objects.get(target_type="place_review", target_id=review.pk)
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.action, ReviewAction.HIDE_PLACE_REVIEW)
        self.assertEqual(log.reason, exact_200)
        self.assertEqual((log.before_status, log.after_status), (ReviewStatus.VISIBLE, ReviewStatus.HIDDEN))

        ok_html = ok_resp.content.decode("utf-8")
        hide_time = timezone.localtime(log.created_at).strftime("%Y-%m-%d %H:%M")
        self.assertIn(f"处理理由：{exact_200}", ok_html)
        self.assertIn(f"处理时间：{hide_time}", ok_html)
        table_match = re.search(r"<table\b.*?</table>", ok_html, flags=re.S)
        self.assertIsNotNone(table_match)
        self.assertNotIn(self.staff.username, table_match.group(0))

        # 重复隐藏或隐藏已删除评价被拦截，不写多余日志
        before_logs = ReviewLog.objects.count()
        repeat_resp = self.client.post(
            self.comments_url,
            {"tab": "place_reviews", "action": "hide_place_review", "target_id": review.pk, "reason": "重复"},
            follow=True,
        )
        self.assertIn("已是隐藏状态", repeat_resp.content.decode("utf-8"))
        del_resp = self.client.post(
            self.comments_url,
            {"tab": "place_reviews", "action": "hide_place_review", "target_id": deleted_review.pk, "reason": "删后隐藏"},
            follow=True,
        )
        self.assertIn("已删除的评价无需再隐藏", del_resp.content.decode("utf-8"))
        self.assertEqual(ReviewLog.objects.count(), before_logs)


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
