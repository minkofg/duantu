"""A10：两用户越权与管理员边界。所有私有入口都在后端按所有者校验。"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from catalog.models import Place
from planning.models import PlanVersion, Trip
from planning.testutils import PASSWORD, T2TestCase, import_catalog, make_users, seed_candidates


class CrossUserTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.ready_trip(order="SYN-A,SYN-B")
        self.preview = self.latest_preview(self.trip)

    def _as_bob(self):
        self.client.force_login(self.bob)

    def test_private_pages_return_404_without_leaking_content(self):
        self._as_bob()
        trip_id = self.trip.pk
        endpoints = [
            ("get", f"/planning/trips/{trip_id}/"),
            ("get", f"/planning/trips/{trip_id}/compare/{self.preview.pk}/"),
            ("get", f"/execution/trips/{trip_id}/"),
            ("get", f"/execution/trips/{trip_id}/idem/adopt:{trip_id}/x/"),
        ]
        for method, url in endpoints:
            with self.subTest(url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, self.trip.name, status_code=404)

    def test_private_writes_return_404(self):
        self._as_bob()
        trip_id = self.trip.pk
        payload = {"expected_revision": 0, "request_key": "bob-key"}
        writes = [
            f"/planning/trips/{trip_id}/conditions/",
            f"/planning/trips/{trip_id}/draft/",
            f"/planning/trips/{trip_id}/preview/",
            f"/planning/trips/{trip_id}/adopt/",
            f"/planning/trips/{trip_id}/delete/",
            f"/execution/trips/{trip_id}/start/",
            f"/execution/trips/{trip_id}/report/",
            f"/execution/trips/{trip_id}/correct/",
            f"/execution/trips/{trip_id}/finish/",
        ]
        for url in writes:
            with self.subTest(url=url):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 404)

        self.trip.refresh_from_db()
        self.assertTrue(Trip.objects.filter(pk=trip_id).exists())
        self.assertEqual(PlanVersion.objects.filter(trip=self.trip, kind="adopted").count(), 0)

    def test_bob_cannot_see_alice_trips_in_his_list(self):
        self._as_bob()
        response = self.client.get("/planning/trips/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.trip.name)

    def test_admin_using_normal_entry_only_touches_own_trips(self):
        admin = User.objects.create_superuser("admin", password=PASSWORD)
        self.client.force_login(admin)
        response = self.client.get(f"/planning/trips/{self.trip.pk}/")
        self.assertEqual(response.status_code, 404)
        listing = self.client.get("/planning/trips/")
        self.assertNotContains(listing, self.trip.name)

    def test_private_admin_registration_is_absent(self):
        from django.contrib import admin as django_admin

        from planning.models import ConditionVersion, IdempotencyRecord, Preview

        registered = set(django_admin.site._registry.keys())
        for model in (Trip, ConditionVersion, PlanVersion, Preview, IdempotencyRecord):
            with self.subTest(model=model.__name__):
                self.assertNotIn(model, registered)


class AnonymousAccessTests(T2TestCase):
    def test_private_pages_redirect_anonymous_to_login(self):
        self.client.logout()
        for url in ("/planning/trips/", "/planning/candidates/", "/execution/trips/1/"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/accounts/login/", response["Location"])

    def test_public_catalog_is_browsable(self):
        self.client.logout()
        place = Place.objects.create(code="REAL-PUBLIC", name="公开景点", kind="attraction", is_synthetic=False)
        listing = self.client.get("/catalog/")
        self.assertContains(listing, place.name)
        self.assertNotContains(listing, "合成甲景点")
        detail = self.client.get("/catalog/place/SYN-A/")
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "来源日期")


class SyntheticWorkbenchCompatibilityTests(T2TestCase):
    def test_unconfirmed_workbench_falls_back_to_synthetic_only_catalog(self):
        trip = self.create_trip()
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertContains(page, '<option value="SYN-O0" selected>')
        self.assertEqual([group["is_synthetic"] for group in page.context["origin_groups"]], [True])


class WriteRequiresPostTests(T2TestCase):
    def test_get_on_write_endpoints_is_rejected(self):
        trip = self.ready_trip(order="SYN-A")
        for url in (
            f"/planning/trips/{trip.pk}/conditions/",
            f"/planning/trips/{trip.pk}/draft/",
            f"/planning/trips/{trip.pk}/preview/",
            f"/planning/trips/{trip.pk}/adopt/",
            f"/execution/trips/{trip.pk}/start/",
            f"/execution/trips/{trip.pk}/report/",
            f"/execution/trips/{trip.pk}/finish/",
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 405)

    def test_post_without_csrf_token_is_rejected(self):
        from django.test import Client

        trip = self.ready_trip(order="SYN-A")
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.alice)
        response = strict.post(
            reverse("planning:save_draft", args=[trip.pk]),
            {"expected_revision": trip.revision, "order": "SYN-A"},
        )
        self.assertEqual(response.status_code, 403)
