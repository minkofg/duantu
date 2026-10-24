"""账号流程测试：注册、登录、退出、昵称、改密。"""

from __future__ import annotations

from datetime import date

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from catalog.models import Place, PlaceReview
from sharing.models import CommentStatus, PublicStatus

from .models import Profile

PASSWORD = "Passw0rd!2026"


class AccountTests(TestCase):
    def test_stale_registration_form_shows_a_fresh_form_link(self):
        url = reverse("accounts:register")
        old_browser = Client(enforce_csrf_checks=True)
        browser = Client(enforce_csrf_checks=True)
        old_page = old_browser.get(url)
        fresh_page = browser.get(url)
        self.assertIn("no-store", fresh_page["Cache-Control"])
        data = {"username": "fresh-traveler", "password1": PASSWORD, "password2": PASSWORD}
        old_token = str(old_page.context["csrf_token"])
        response = browser.post(url, {**data, "csrfmiddlewaretoken": old_token})
        self.assertContains(response, "重新打开注册页", status_code=403)
        self.assertFalse(User.objects.filter(username=data["username"]).exists())

        fresh_token = str(browser.get(url).context["csrf_token"])
        response = browser.post(url, {**data, "csrfmiddlewaretoken": fresh_token})
        self.assertRedirects(response, reverse("planning:trip_list"))
        self.assertTrue(User.objects.filter(username=data["username"]).exists())

    def test_register_only_renders_username_and_passwords(self):
        response = self.client.get(reverse("accounts:register"))
        self.assertEqual(list(response.context["form"].fields), ["username", "password1", "password2"])
        self.assertNotContains(response, 'name="nickname"')

    def test_register_creates_profile_and_logs_in(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "carol" * 10,
                "nickname": "卡罗",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        self.assertRedirects(response, reverse("planning:trip_list"))
        user = User.objects.get(username="carol" * 10)
        self.assertEqual(Profile.objects.get(user=user).nickname, "")
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertContains(self.client.get(reverse("accounts:profile")), user.username)

    def test_weak_password_is_rejected(self):
        for idx, bad_pwd in enumerate(("a1234", "12345", "123456", "12345678", "abcdef", "Abcdef")):
            username = f"dave-bad-{idx}"
            with self.subTest(password=bad_pwd):
                response = self.client.post(
                    reverse("accounts:register"),
                    {"username": username, "nickname": "", "password1": bad_pwd, "password2": bad_pwd},
                )
                self.assertEqual(response.status_code, 200)
                self.assertFalse(User.objects.filter(username=username).exists())

    def test_simplified_letter_and_digit_passwords_are_accepted(self):
        for idx, (username, good_pwd) in enumerate(
            (
                ("simple-lower", "a12345"),
                ("simple-upper", "Abc123"),
                ("dave", "dave12"),
            )
        ):
            with self.subTest(username=username, password=good_pwd):
                response = self.client.post(
                    reverse("accounts:register"),
                    {"username": username, "nickname": "", "password1": good_pwd, "password2": good_pwd},
                )
                self.assertEqual(response.status_code, 302)
                self.assertTrue(User.objects.filter(username=username).exists())
                self.client.logout()

    def test_duplicate_username_is_rejected(self):
        User.objects.create_user("erin", password=PASSWORD)
        response = self.client.post(
            reverse("accounts:register"),
            {"username": "erin", "nickname": "", "password1": PASSWORD, "password2": PASSWORD},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.filter(username="erin").count(), 1)

    def test_login_and_logout(self):
        User.objects.create_user("frank", password=PASSWORD)
        ok = self.client.post(reverse("accounts:login"), {"username": "frank", "password": PASSWORD})
        self.assertEqual(ok.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

        out = self.client.post(reverse("accounts:logout"))
        self.assertEqual(out.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_user_login_keeps_safe_next_and_staff_can_use_the_site(self):
        User.objects.create_user("site-staff", password=PASSWORD, is_staff=True)
        url = reverse("accounts:login")
        credentials = {"username": "site-staff", "password": PASSWORD}
        target = reverse("accounts:profile")
        self.assertRedirects(self.client.post(url, {**credentials, "next": target}), target)
        self.client.logout()
        self.assertRedirects(self.client.post(url, credentials), reverse("planning:trip_list"))

    def test_admin_login_rejects_non_staff_and_inactive_accounts(self):
        User.objects.create_user("normal", password=PASSWORD)
        User.objects.create_user("inactive", password=PASSWORD, is_staff=True, is_active=False)
        url = reverse("accounts:admin_login")
        for username in ("normal", "inactive"):
            with self.subTest(username=username):
                response = self.client.post(url, {"username": username, "password": PASSWORD})
                self.assertTrue(response.context["form"].non_field_errors())
                self.assertNotIn("_auth_user_id", self.client.session)

    def test_admin_login_accepts_staff_and_only_portal_next(self):
        User.objects.create_user("staff", password=PASSWORD, is_staff=True)
        url = reverse("accounts:admin_login")
        overview = reverse("management:overview")
        target = reverse("management:places") + "?q=park"
        response = self.client.get(target, follow=True)
        self.assertEqual(response.request["PATH_INFO"], url)
        self.assertEqual(response.context["next"], target)
        self.assertNotContains(response, "去注册")
        credentials = {"username": "staff", "password": PASSWORD}
        for next_url, expected in (
            (target, target),
            ("", overview),
            ("https://example.com/manage/", overview),
            (reverse("accounts:profile"), overview),
            ("/manage/missing/", overview),
        ):
            with self.subTest(next_url=next_url):
                self.assertRedirects(self.client.post(url, {**credentials, "next": next_url}), expected)
                self.client.logout()

    def test_portal_guides_signed_in_normal_user_without_redirect_loop(self):
        user = User.objects.create_user("signed-in")
        self.client.force_login(user)
        response = self.client.get(reverse("management:overview"), follow=True)
        self.assertEqual(len(response.redirect_chain), 1)
        self.assertEqual(response.request["PATH_INFO"], reverse("accounts:admin_login"))
        self.assertContains(response, "管理员登录")
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_django_admin_keeps_its_own_login(self):
        admin = reverse("admin:index")
        login = reverse("admin:login")
        self.assertRedirects(self.client.get(admin), f"{login}?next={admin}")
        self.assertTemplateUsed(self.client.get(login), "admin/login.html")

    def test_logout_requires_post(self):
        User.objects.create_user("gina", password=PASSWORD)
        self.client.login(username="gina", password=PASSWORD)
        response = self.client.get(reverse("accounts:logout"))
        self.assertEqual(response.status_code, 405)

    def test_nickname_update(self):
        user = User.objects.create_user("helen", password=PASSWORD)
        self.client.force_login(user)
        response = self.client.post(reverse("accounts:profile"), {"nickname": "海伦"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Profile.for_user(user).nickname, "海伦")

    def test_password_change_requires_old_password(self):
        user = User.objects.create_user("ivan", password=PASSWORD)
        self.client.force_login(user)

        wrong = self.client.post(
            reverse("accounts:password"),
            {"old_password": "WrongPass!2026", "new_password1": "NewPass!2026", "new_password2": "NewPass!2026"},
        )
        self.assertEqual(wrong.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password(PASSWORD))

        ok = self.client.post(
            reverse("accounts:password"),
            {"old_password": PASSWORD, "new_password1": "a12345", "new_password2": "a12345"},
        )
        self.assertEqual(ok.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.check_password("a12345"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

        # 太短、纯数字、纯字母的新密码在改密页同样被拒
        page = self.client.get(reverse("accounts:password"))
        self.assertContains(page, "至少 6 位，且必须同时包含英文字母和数字")
        for bad_pwd in ("a1234", "123456", "abcdef"):
            rejected = self.client.post(
                reverse("accounts:password"),
                {"old_password": "a12345", "new_password1": bad_pwd, "new_password2": bad_pwd},
            )
            self.assertEqual(rejected.status_code, 200)
            user.refresh_from_db()
            self.assertTrue(user.check_password("a12345"))

    def test_profile_requires_login(self):
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])


    def test_invalid_nickname_displays_validation_error(self):
        user = User.objects.create_user("nickname-validation")
        self.client.force_login(user)
        response = self.client.post(reverse("accounts:profile"), {"nickname": "旅" * 41})
        self.assertContains(response, 'role="alert"')
        self.assertTrue(response.context["form"]["nickname"].errors)
        self.assertEqual(Profile.for_user(user).nickname, "")

    def test_profile_defaults_to_username_and_links_empty_stats(self):
        user = User.objects.create_user("traveler", date_joined="2026-10-01T12:00:00+00:00")
        self.client.force_login(user)
        response = self.client.get(reverse("accounts:profile"))
        self.assertContains(response, "我的旅行")
        self.assertContains(response, "用户名 traveler")
        self.assertContains(response, '<time datetime="2026-10-01">2026年10月1日</time>', html=True)
        self.assertEqual([count for _, count, _ in response.context["travel_cards"]], [0, 0, 0, 0])
        for label, _, destination in response.context["travel_cards"]:
            self.assertContains(response, f'<a class="card h-100 text-decoration-none p-3" href="{reverse(destination)}">'
                                f'<span class="text-body">{label}</span><strong class="fs-2">0</strong></a>', html=True)

    def test_profile_counts_own_travel_records_for_users_and_staff(self):
        traveler = User.objects.create_user("traveler")
        staff = User.objects.create_superuser("staff")
        trip_date = date(2026, 10, 24)
        place = Place.objects.create(code="profile-place", name="景点", kind="attraction", planning_allowed=False)
        traveler.candidates.create(place=place)
        traveler.trips.create(name="独立行程", trip_date=trip_date)
        plan_data = dict(start_date=trip_date, end_date=trip_date, origin=place, lodging=place,
                         budget_cents=1000, conditions={}, days=[], catalog_revision=1)
        traveler.multiday_plans.create(name="跨日预览", **plan_data)
        adopted = traveler.multiday_plans.create(name="跨日计划", adopted_at=traveler.date_joined, **plan_data)
        traveler.trips.create(name="跨日子行程", trip_date=trip_date, multiday=adopted)

        for status in PublicStatus:
            traveler.public_routes.create(title=status.label, status=status)
        staff_route = staff.public_routes.create(title="管理员的公开路线")
        for status in CommentStatus:
            traveler.public_comments.create(public_route=staff_route, body=status.label, status=status)
        staff.public_comments.create(public_route=staff_route, body="管理员评论")
        PlaceReview.objects.create(place=place, author=traveler, body="景点评价")

        for user, counts in ((traveler, [3, 1, 1, 2]), (staff, [0, 0, 1, 1])):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse("accounts:profile"), {"user": staff.pk if user == traveler else traveler.pk})
                self.assertEqual([count for _, count, _ in page.context["travel_cards"]], counts)

    def test_profile_reads_only_current_accounts_saved_map_preference(self):
        user = User.objects.create_user("map-traveler")
        other = User.objects.create_user("other-map-traveler")
        Profile.for_user(other)
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        url = reverse("accounts:profile")
        page = client.get(url)
        self.assertContains(page, '<option value="amap" selected>高德地图</option>', html=True)
        response = client.post(reverse("maps:preference"), {
            "csrfmiddlewaretoken": str(page.context["csrf_token"]), "provider": "baidu", "user": other.pk,
        })
        self.assertEqual(response.json(), {"ok": True, "provider": "baidu"})
        self.assertContains(client.get(url), '<option value="baidu" selected>百度地图</option>', html=True)
        self.assertEqual(Profile.for_user(other).map_provider, "amap")
