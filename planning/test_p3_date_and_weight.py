from datetime import date
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from catalog.models import Place
from .calc_adapter import _window_resolution_for_version
from .errors import InvalidInput
from .multiday_views import MultiDayForm
from .test_realdata_business_v8 import ORIGIN, V8ImportedCatalogMixin
from .views import _parse_date
from maps.public_preview import _compact_pixels


class PlanningDateBoundaryTests(SimpleTestCase):
    def test_background_compaction_keeps_corners_and_backtracking(self):
        self.assertEqual(_compact_pixels([(0, 0), (0, 0), (1, 0), (2, 0), (2, 1), (2, 0)]),
                         [(0, 0), (2, 0), (2, 1), (2, 0)])
        self.assertEqual(_compact_pixels([(0, 0), (1, 1), (2, 2), (3, 1)]), [(0, 0), (2, 2), (3, 1)])
    def test_single_day_and_multiday_reject_the_same_out_of_range_years(self):
        for text in ("1999-12-31", "2199-12-30", "2200-01-02"):
            with self.subTest(date=text):
                with self.assertRaises(InvalidInput): _parse_date(text)
                form = MultiDayForm({"start_date": text, "end_date": text}, catalog={})
                self.assertFalse(form.is_valid())
                self.assertIn("start_date", form.errors)

    def version(self, checked=date(2026, 10, 31), *, synthetic=False, raw=None):
        return SimpleNamespace(
            place=SimpleNamespace(is_synthetic=synthetic, kind="attraction", dataset=SimpleNamespace(checked_at=checked)),
            source_metadata={"provenance": {"window_resolution_input": raw}} if raw else {},
            window_status="known", open_windows=[[32400, 64800]], last_entry_sod=None,
        )

    def test_static_reference_expires_after_one_calendar_year(self):
        version = self.version()
        self.assertEqual(_window_resolution_for_version(version, "2027-10-31")["status"], "known")
        expired = _window_resolution_for_version(version, "2027-11-01")
        self.assertEqual(expired["status"], "pending_source")
        self.assertEqual(expired["windows"], [])
        self.assertIn("重新核验", expired["note"])

    def test_leap_day_and_missing_verification_are_explicit(self):
        self.assertEqual(_window_resolution_for_version(self.version(date(2024, 2, 29)), "2025-02-28")["status"], "known")
        self.assertEqual(_window_resolution_for_version(self.version(date(2024, 2, 29)), "2025-03-01")["status"], "pending_source")
        self.assertEqual(_window_resolution_for_version(self.version(None), "2026-11-14")["status"], "pending_source")

    def test_synthetic_fixtures_are_not_given_a_real_venue_expiry(self):
        self.assertEqual(_window_resolution_for_version(self.version(synthetic=True), "2099-11-14")["status"], "known")

    def test_real_venue_without_opening_restrictions_still_needs_current_reference_data(self):
        version = self.version()
        version.window_status = "not_applicable"
        version.open_windows = []
        self.assertEqual(_window_resolution_for_version(version, "2026-11-14")["status"], "not_applicable")
        self.assertEqual(_window_resolution_for_version(version, "2027-11-01")["status"], "pending_source")

    def test_explicit_sourced_date_bounds_remain_authoritative(self):
        raw = {"status": "known", "weekday_windows": [{"start_date": "2026-01-01", "end_date": "2028-12-31",
            "weekdays": [1, 2, 3, 4, 5, 6, 7], "open_start_sod": 32400, "open_end_sod": 64800}]}
        self.assertEqual(_window_resolution_for_version(self.version(raw=raw), "2028-11-14")["status"], "known")
        expired = _window_resolution_for_version(self.version(raw=raw), "2029-11-14")
        self.assertEqual(expired["status"], "pending_source")
        self.assertIn("重新核验", expired["note"])


class ResultWeightTests(V8ImportedCatalogMixin, TestCase):
    def test_expired_weekly_closure_does_not_claim_the_venue_is_closed(self):
        from .assistant_tools import find_places
        from .calc_adapter import readiness_conflicts
        place = Place.objects.get(code="CS-REAL-26")
        origin = Place.objects.get(code=ORIGIN)
        version = place.latest_version()
        day = date(2027, 11, 1)  # Monday, after the 2026-10-31 verification anniversary.
        resolution = _window_resolution_for_version(version, day)
        conflicts = readiness_conflicts(order=[place.code], origin_code=ORIGIN, trip_date=day,
            used_versions={place.code: version.pk, ORIGIN: origin.latest_version().pk},
            confirmed_reservation_codes=[place.code], candidate_codes=[place.code],
            window_resolutions={place.code: resolution})
        self.assertIn("DATE_WINDOW_PENDING", [item["code"] for item in conflicts])
        self.assertNotIn("PLACE_CLOSED_ON_DATE", [item["code"] for item in conflicts])
        row = find_places({"query": place.code, "trip_date": day.isoformat()})[0]
        self.assertIn("重新核验", row["hours"])
        self.assertNotIn("闭馆", row["hours"])

    def test_result_keeps_atlas_interactions_without_megabyte_svg_markup(self):
        response = self.client.post(reverse("planning:guided_plan"), {
            "request_key": "p3-light-map", "trip_date": "2026-11-14", "origin_code": ORIGIN,
            "depart": "07:00", "deadline": "22:00", "budget_yuan": "200", "strategy": "ga",
            "candidate_codes": ["CS-REAL-08", "CS-REAL-10", "CS-REAL-32"],
            "must_visit_codes": ["CS-REAL-08", "CS-REAL-10", "CS-REAL-32"],
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(response.url)
        self.assertContains(page, "data-public-map-preview")
        self.assertContains(page, "public-atlas-water")
        self.assertContains(page, "public-atlas-parks")
        self.assertContains(page, 'id="map-panel-data"')
        self.assertContains(page, "使用这条路线")
        self.assertLess(len(page.content), 500_000, f"Result HTML: {len(page.content)} bytes")
