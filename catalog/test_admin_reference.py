from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from .admin_reference import reference_info
from .models import CatalogDataset, CatalogState, Place, PlaceVersion
from .validity import reference_deadline


class AdminReferenceTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("reference-admin", password="Reference-Test-2026")
        self.client.force_login(self.admin)
        self.places = {}
        for key, checked in (("current", date(2025, 11, 14)), ("expired", date(2025, 11, 13)), ("missing", None)):
            dataset = CatalogDataset.objects.create(key=key, title=key, checked_at=checked)
            place = Place.objects.create(code=key, name=key, kind="attraction", is_synthetic=False, dataset=dataset)
            PlaceVersion.objects.create(place=place, version_no=1)
            self.places[key] = place
        self.places["origin"] = Place.objects.create(code="origin", name="起点", kind="origin", is_synthetic=False)
        self.today = patch("catalog.admin_reference.timezone.localdate", return_value=date(2026, 11, 14))
        self.today.start()
        self.addCleanup(self.today.stop)

    def test_calendar_anniversary_is_inclusive_and_leap_day_is_shared(self):
        self.assertEqual(reference_deadline(date(2024, 2, 29)), date(2025, 2, 28))
        self.assertEqual(reference_info(self.places["current"])["state"], "current")
        self.assertEqual(reference_info(self.places["expired"])["state"], "expired")
        self.assertEqual(reference_info(self.places["missing"])["state"], "missing")
        self.assertEqual(reference_info(self.places["origin"])["state"], "exempt")

    def test_finite_official_calendar_is_not_mislabelled_expired(self):
        place = self.places["expired"]
        PlaceVersion.objects.create(place=place, version_no=2, source_metadata={"provenance": {
            "window_resolution_input": {"weekday_windows": [{"start_date": "2026-11-01", "end_date": "2026-11-30"}]},
        }})
        self.assertEqual(reference_info(place)["state"], "current")
        self.assertTrue(reference_info(place)["calendar"])

    def test_filter_preserves_search_and_does_not_write_verification(self):
        before = CatalogState.current()
        url = reverse("admin:catalog_place_changelist")
        for state in ("current", "expired", "missing"):
            response = self.client.get(url, {"reference_state": state})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(list(response.context["cl"].queryset.values_list("code", flat=True)), [state])
        response = self.client.get(url, {"reference_state": "expired", "q": "current"})
        self.assertEqual(response.context["cl"].queryset.count(), 0)
        self.assertContains(response, "缺核验日期")
        self.assertEqual(CatalogState.current(), before)
        self.assertEqual(self.places["expired"].dataset.checked_at, date(2025, 11, 13))

    def test_recheck_entry_respects_dataset_permission_and_explains_scope(self):
        place = self.places["current"]
        url = reverse("admin:catalog_place_change", args=[place.pk])
        response = self.client.get(url)
        self.assertContains(response, "核验所属数据集")
        self.assertContains(response, "2026-11-14")
        dataset_url = reverse("admin:catalog_catalogdataset_change", args=[place.dataset_id])
        self.assertContains(self.client.get(dataset_url), "1 个节点")
        staff = get_user_model().objects.create_user("place-reader", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_place"))
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(url), "核验所属数据集")
        self.assertEqual(self.client.get(dataset_url).status_code, 403)

    def test_add_form_still_renders(self):
        self.assertEqual(self.client.get(reverse("admin:catalog_place_add")).status_code, 200)
