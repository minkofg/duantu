"""账号流程测试：注册、登录、退出、昵称、改密。"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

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

    def test_register_creates_profile_and_logs_in(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "carol",
                "nickname": "卡罗",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username="carol")
        self.assertEqual(Profile.for_user(user).nickname, "卡罗")
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_weak_password_is_rejected(self):
        response = self.client.post(
            reverse("accounts:register"),
            {"username": "dave", "nickname": "", "password1": "12345678", "password2": "12345678"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="dave").exists())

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
            {"old_password": PASSWORD, "new_password1": "NewPass!2026", "new_password2": "NewPass!2026"},
        )
        self.assertEqual(ok.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.check_password("NewPass!2026"))

    def test_profile_requires_login(self):
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
