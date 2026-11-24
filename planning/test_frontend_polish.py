"""Presentation changes preserve ownership, deletion guards and full-filter statistics."""
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from html.parser import HTMLParser
import json

from django.test import TestCase
from django.urls import reverse
from catalog.models import Place
from . import assistant_tools
from .models import MultiDayPlan, Trip
from .multiday_views import MultiDayForm
from .test_realdata_business import V8ImportedCatalogMixin
from .testutils import T2TestCase


class JourneyIndexTests(T2TestCase):
    def plan(self, name="跨日预览", owner=None):
        origin = Place.objects.get(code="SYN-O0")
        return MultiDayPlan.objects.create(owner=owner or self.alice, name=name,
            start_date=date(2026, 11, 21), end_date=date(2026, 11, 23), origin=origin, lodging=origin,
            budget_cents=10000, conditions={}, days=[], catalog_revision=1)

    def test_mixed_total_filter_and_pages_include_each_owned_plan_once(self):
        for index in range(8):
            Trip.objects.create(owner=self.alice, name=f"单日{index}", trip_date="2026-11-21")
        for index in range(14):
            self.plan(f"跨日{index}")
        self.plan("他人跨日", owner=self.bob)
        Trip.objects.create(owner=self.bob, name="他人单日", trip_date="2026-11-21")
        url = reverse("planning:trip_list")
        first = self.client.get(url)
        self.assertEqual(first.context["journey_total"], 22)
        self.assertEqual(len(first.context["trips"]), 8)
        self.assertEqual(len(first.context["multiday_plans"]), 14)
        page1 = first.context["journey_page"]
        second = self.client.get(url, {"page": 2}).context["journey_page"]
        self.assertEqual((len(page1.object_list), len(second.object_list)), (12, 10))
        ids1 = {item["uid"] for item in page1}
        ids2 = {item["uid"] for item in second}
        self.assertFalse(ids1 & ids2)
        self.assertEqual(len(ids1 | ids2), 22)
        for item in [*page1, *second]:
            self.assertEqual(item["object"].owner_id, self.alice.pk)
        multi = self.client.get(url, {"kind": "multiday"})
        self.assertEqual(multi.context["journey_filtered_total"], 14)
        self.assertEqual({item["kind"] for item in multi.context["journey_page"]}, {"multiday"})
        self.assertIn("kind=multiday", multi.context["journey_page_query"])
        singles = self.client.get(url, {"kind": "single"})
        self.assertEqual(singles.context["journey_filtered_total"], 8)
        self.assertEqual({item["kind"] for item in singles.context["journey_page"]}, {"single"})

    def test_running_day_protects_multiday_delete_and_child_is_not_counted_twice(self):
        plan = self.plan()
        Trip.objects.create(owner=self.alice, multiday=plan, name="执行中的一天",
                            trip_date="2026-11-21", status="in_progress")
        page = self.client.get(reverse("planning:trip_list"))
        self.assertEqual(page.context["journey_total"], 1)
        self.assertFalse(page.context["journey_page"][0]["can_delete"])
        self.assertNotIn(f'data-dialog-open="delete-multiday-{plan.pk}"', page.content.decode())
        response = self.client.post(reverse("planning:multiday_delete", args=[plan.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertTrue(MultiDayPlan.objects.filter(pk=plan.pk).exists())

    def test_preview_can_be_deleted_through_the_existing_owner_only_route(self):
        plan = self.plan()
        page = self.client.get(reverse("planning:trip_list"))
        self.assertIn(f'data-dialog-open="delete-multiday-{plan.pk}"', page.content.decode())
        self.assertEqual(self.client.post(reverse("planning:multiday_delete", args=[plan.pk])).status_code, 302)
        self.assertFalse(MultiDayPlan.objects.filter(pk=plan.pk).exists())


class ExperimentPairPagingTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.alice.is_staff = True
        self.alice.save(update_fields=["is_staff"])

    def frozen_batch(self, root):
        folder = root / "experiments/artifacts/formal-realdata/qa-pair-paging"
        folder.mkdir(parents=True)
        (folder / "冻结-第一步-请求前.json").write_text(json.dumps({"params": {}, "model_request": {}, "rules": {}}), encoding="utf-8")
        (folder / "汇总.json").write_text(json.dumps({"denominator": {"planned_logical_runs": 24}, "model": {"cost": {}}}), encoding="utf-8")
        # The frozen file deliberately stores all A rows before B rows.
        records = [{"kind": "complete", "task_id": "T01", "seed": seed, "group": group,
                    "group_label": group, "formally_passed": True, "quality": {"drive_seconds": 60},
                    "timing": {"search_ms": 100 if group == "random" else 50}, "stop_reason": "budget_exhausted"}
                   for group in ("random", "fixture") for seed in range(12)]
        (folder / "逐条运行.jsonl").write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")

    def test_pairs_stay_together_without_changing_full_filter_comparison(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.frozen_batch(root)
            with self.settings(BASE_DIR=root):
                url = reverse("planning:validation_detail", args=["qa-pair-paging"])
                first, second = self.client.get(url), self.client.get(url, {"page": 2})
                self.assertEqual(len(first.context["rows"]), 24)
                self.assertEqual(len(second.context["rows"]), 24)
                pairs1, pairs2 = first.context["pair_page"], second.context["pair_page"]
                self.assertEqual((len(pairs1), len(pairs2)), (10, 2))
                seeds = []
                for pair in [*pairs1, *pairs2]:
                    self.assertEqual({row["group"] for row in pair}, {"random", "fixture"})
                    self.assertEqual(len({row["seed"] for row in pair}), 1)
                    seeds.append(pair[0]["seed"])
                self.assertEqual(len(set(seeds)), 12)
                for response in (first, second):
                    text = response.content.decode()
                    self.assertIn("12 / 12 条", text)
                filtered = self.client.get(url, {"task": "T01", "seed": "3", "page": 999})
                self.assertEqual(len(filtered.context["rows"]), 2)
                self.assertEqual(len(filtered.context["pair_page"]), 1)
                self.assertIn("seed=3", filtered.context["pair_page_query"])


class MultiDaySelectionMetadataTests(V8ImportedCatalogMixin, TestCase):
    def test_missing_version_is_presented_as_unknown_in_both_selection_forms(self):
        known = Place.objects.get(code="CS-REAL-10")
        place = Place.objects.create(code="QA-NO-VERSION", name="测试资料未登记", kind="attraction",
                                     is_synthetic=False, dataset=known.dataset)
        class Cards(HTMLParser):
            def __init__(self):
                super().__init__(); self.cards = {}
            def handle_starttag(self, tag, attributes):
                attrs = dict(attributes)
                if tag == 'article' and 'data-code' in attrs:
                    self.cards[attrs['data-code']] = attrs
        parser = Cards()
        parser.feed(self.client.get(reverse("planning:guided_plan")).content.decode())
        self.assertEqual(parser.cards[place.code]['data-reservation'], 'unknown')
        form = MultiDayForm(catalog=assistant_tools.catalog_for(None))
        row = next(row for row in form.candidate_options if row['code'] == place.code)
        self.assertIsNone(row['ticket'])
        self.assertIsNone(row['duration_seconds'])
        self.assertEqual(row['reservation'], 'unknown')

    def test_metadata_preserves_original_checkbox_name_value_and_known_status(self):
        form = MultiDayForm(catalog=assistant_tools.catalog_for(None))
        options = form.candidate_options
        option = next(row for row in options if row["code"] == "CS-REAL-10")
        place = Place.objects.get(code="CS-REAL-10")
        self.assertEqual(option["ticket"], 4000)
        self.assertEqual(option["duration_seconds"], 10800)
        self.assertEqual(option["reservation"], "not_required")
        self.assertEqual(option["control"].data["name"], "candidates")
        self.assertEqual(str(option["control"].data["value"]), str(place.pk))
