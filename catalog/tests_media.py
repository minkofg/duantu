from dataclasses import asdict
from datetime import date
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from catalog.media import CITY_PHOTO, PLACE_PHOTOS
from catalog.models import CatalogDataset, Place
from planning.models import MultiDayPlan, Trip
from planning.presentation import multiday_cover, trip_cover


class MediaManifestTests(SimpleTestCase):
    def test_manifest_covers_independent_real_places_with_decodable_webp_and_credits(self):
        self.assertEqual(set(PLACE_PHOTOS), {
            f"CS-REAL-{number:02d}" for number in range(1, 33) if number != 31
        })
        for photo in (CITY_PHOTO, *PLACE_PHOTOS.values()):
            with self.subTest(path=photo.static_path):
                self.assertTrue(all(value.strip() for field, value in asdict(photo).items() if field != "note"))
                self.assertTrue(photo.source_url.startswith("https://commons.wikimedia.org/wiki/File:"))
                self.assertTrue(photo.license_url.startswith("https://creativecommons.org/"))
                path = finders.find(photo.static_path)
                self.assertIsNotNone(path)
                with Image.open(path) as image:
                    image.load()
                    self.assertEqual(image.format, "WEBP")
                    self.assertGreaterEqual(image.width, 960)
                    self.assertGreaterEqual(min(image.size), 540)
                    self.assertGreater(image.width, image.height)
                    self.assertLessEqual(max(image.size), 1200)
                    self.assertIsNotNone(image.getbbox())

    def test_trip_covers_use_route_order_and_skip_unconfigured_places(self):
        order = ["CS-START-PRESET-01", "CS-REAL-04", "CS-REAL-24"]
        draft = SimpleNamespace(adopted_plan=None, current_condition=SimpleNamespace(candidate_codes=order))
        self.assertIs(trip_cover(draft), PLACE_PHOTOS["CS-REAL-04"])
        draft.adopted_plan = SimpleNamespace(order=list(reversed(order)))
        self.assertIs(trip_cover(draft), PLACE_PHOTOS["CS-REAL-24"])
        draft.adopted_plan.order = ["SYN-01"]
        self.assertIs(trip_cover(draft), CITY_PHOTO)
        self.assertIs(trip_cover(SimpleNamespace(adopted_plan=None, current_condition=None)), CITY_PHOTO)

        plan = SimpleNamespace(days=[{}, {"order": ["SYN-01"]}, {"order": order}, {"order": ["CS-REAL-24"]}])
        self.assertIs(multiday_cover(plan), PLACE_PHOTOS["CS-REAL-04"])
        self.assertIs(multiday_cover(SimpleNamespace(days=[{}, {"order": ["CS-REAL-31"]}])), CITY_PHOTO)


class PlaceMediaRenderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        dataset = CatalogDataset.objects.create(key="media-test", title="景点图片测试", is_synthetic=False)
        cls.place = Place.objects.create(
            code="CS-REAL-04", name="湖南博物院", kind="attraction", dataset=dataset, is_synthetic=False,
        )
        Place.objects.create(
            code="CS-START-PRESET-01", name="预设起点", kind="origin", dataset=dataset, is_synthetic=False,
        )
        cls.demo = Place.objects.create(code="SYN-ART", name="演示景点", kind="attraction", is_synthetic=True)
        cls.without_photo = Place.objects.create(
            code="REAL-NO-PHOTO", name="缺图测试景点", kind="attraction", dataset=dataset, is_synthetic=False,
        )
        cls.user = get_user_model().objects.create_user(username="media-render")

    def test_listing_and_detail_use_shared_photo_credit(self):
        photo = PLACE_PHOTOS[self.place.code]
        listing = self.client.get(reverse("catalog:place_list"))
        self.assertContains(listing, 'id="sources"')
        self.assertContains(listing, photo.static_path)
        for entry in (CITY_PHOTO, *PLACE_PHOTOS.values()):
            self.assertContains(listing, entry.source_url)
        detail = self.client.get(reverse("catalog:place_detail", args=[self.place.code]))
        for value in (photo.static_path, photo.alt, photo.author, photo.source_url, photo.license_url):
            self.assertContains(detail, value)
        self.assertContains(detail, "资料来源与说明")
        self.assertNotContains(detail, CITY_PHOTO.source_url)

    def test_missing_photo_uses_svg_in_catalog_and_planning(self):
        listing = self.client.get(reverse("catalog:place_list"), {"q": self.without_photo.code})
        self.assertContains(listing, self.without_photo.name)
        self.assertContains(listing, 'class="destination-illustration"')
        self.assertNotContains(listing, 'class="venue-photo"')
        detail = self.client.get(reverse("catalog:place_detail", args=[self.demo.code]))
        self.assertContains(detail, 'class="detail-photo workflow-illustration"')
        thumbnail = render_to_string("planning/_place_art.html", {"code": self.demo.code, "place": self.demo})
        self.assertIn("<svg", thumbnail)
        self.assertNotIn("<img", thumbnail)

    def test_timeline_and_guided_planner_render_manifest_photos(self):
        self.client.force_login(self.user)
        guided = self.client.get(reverse("planning:guided_plan"))
        self.assertContains(guided, PLACE_PHOTOS[self.place.code].static_path)
        timeline = render_to_string("planning/_route_timeline.html", {
            "route_rows": [
                {"kind": "visit", "code": self.place.code, "place": self.place, "start_sod": 36000, "end_sod": 39600},
                {"kind": "visit", "code": self.demo.code, "place": self.demo, "start_sod": 40000, "end_sod": 43600},
            ],
            "condition": {"reserved_codes": []},
        })
        self.assertIn(PLACE_PHOTOS[self.place.code].static_path, timeline)
        self.assertIn('class="workflow-illustration"', timeline)

    def test_trip_list_sets_alt_and_place_flag_for_both_types(self):
        self.client.force_login(self.user)
        day = date(2026, 11, 22)
        Trip.objects.create(owner=self.user, name="单日草稿", trip_date=day)
        MultiDayPlan.objects.create(
            owner=self.user, name="跨日预览", start_date=day, end_date=day,
            origin=self.place, lodging=self.place, budget_cents=0, conditions={},
            days=[{"order": [self.place.code]}], catalog_revision=1,
        )
        response = self.client.get(reverse("planning:trip_list"))
        single, multiday = (next(entry for entry in response.context["journey_page"] if entry["kind"] == kind)
                            for kind in ("single", "multiday"))
        self.assertFalse(single["cover_is_place"])
        self.assertTrue(multiday["cover_is_place"])
        for photo in (CITY_PHOTO, PLACE_PHOTOS[self.place.code]):
            self.assertContains(response, f'alt="{photo.alt}"')
            self.assertContains(response, photo.static_path)
