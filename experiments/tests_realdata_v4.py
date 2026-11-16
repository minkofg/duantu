"""REAL-DS-CS v4: actual catalog consumer and offline interest/GA integration.

Database writes use Django's isolated TestCase database. No model adapters are called.
"""
from __future__ import annotations

import copy
import json
from io import StringIO
from tempfile import TemporaryDirectory
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from catalog.models import CatalogDataset, Place, PlaceVersion, TransportLeg
from experiments import realdata as rd
from routesearch import RouteEvaluator, SearchParams, input_from_dict, run_measured_search

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V3_CANDIDATE = DOCS / "真实景点资料-20261030-审查修订候选.json"
V4_CANDIDATE = DOCS / "真实景点资料-20261030.4-review.json"
V4_SNAPSHOT = DOCS / "REAL-DS-CS-2026-10-30.4-review-编译快照.json"
V4_MATRIX = DOCS / "REAL-DS-CS-2026-10-30.4-review-有向交通矩阵.json"
DATE = "2026-10-30"
ORIGIN = "CS-START-PRESET-01"


def empty_matrix():
    return {"pairs": [], "unknown_pairs": [], "nodes": [], "generated_on": DATE, "engine": rd.OSRM_ENGINE_NOTE}


def save_records(records: dict, directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    return path


class RealDataV4ConsumerTests(TestCase):
    """The compiled v4 package is consumed and read back through import_real_catalog."""

    def test_v4_real_consumer_import_retains_sources_tags_and_prior_version(self):
        self.assertTrue(V3_CANDIDATE.exists())
        self.assertTrue(V4_CANDIDATE.exists())
        self.assertTrue(V4_SNAPSHOT.exists())
        self.assertTrue(V4_MATRIX.exists())
        resources = rd.load_resources(V4_CANDIDATE)
        public_position = next(node for node in resources["nodes"] if node["code"] == "CS-REAL-07")
        self.assertTrue(rd.position_ready(public_position), "有来源的公开坐标类型必须能参与道路矩阵")

        resources_v3 = rd.load_resources(V3_CANDIDATE)
        snapshot_v3 = rd.compile_snapshot(resources_v3, empty_matrix(), on_date=DATE)
        records_v3 = rd.catalog_records(snapshot_v3)
        snapshot_v4 = json.loads(V4_SNAPSHOT.read_text(encoding="utf-8"))
        matrix = json.loads(V4_MATRIX.read_text(encoding="utf-8"))
        self.assertEqual(snapshot_v4["dataset"]["key"], "REAL-DS-CS/2026-10-30.4-review")
        self.assertEqual(len(matrix["pairs"]), len(matrix["nodes"]) * (len(matrix["nodes"]) - 1))
        records_v4 = rd.catalog_records(snapshot_v4)
        compiled_places = {item["code"]: item for item in records_v4["places"]}
        for code in ("CS-REAL-22", "CS-REAL-23"):
            with self.subTest(code=code):
                self.assertEqual(compiled_places[code]["version"]["ticket_price_status"], "known")
                self.assertEqual(compiled_places[code]["version"]["ticket_value_kind"], "known_reference")

        with TemporaryDirectory(prefix="t6_v4_real_consumer_") as temp:
            directory = Path(temp)
            old_path = save_records(records_v3, directory, "v3-compiled.json")
            new_path = save_records(records_v4, directory, "v4-compiled.json")
            call_command("import_real_catalog", path=str(old_path), apply=True, stdout=StringIO())
            old_place = Place.objects.get(code="CS-REAL-04")
            old_version = PlaceVersion.objects.get(place=old_place, version_no=1)
            old_snapshot = copy.deepcopy(old_version.source_metadata)
            self.assertEqual(old_place.dataset.key, "REAL-DS-CS/2026-10-30.3-review")

            call_command("import_real_catalog", path=str(new_path), apply=True, stdout=StringIO())

        dataset = CatalogDataset.objects.get(key="REAL-DS-CS/2026-10-30.4-review")
        self.assertFalse(dataset.planning_ready)
        place = Place.objects.get(code="CS-REAL-21")
        self.assertFalse(place.is_enabled)
        self.assertFalse(place.planning_allowed)
        self.assertEqual(place.verification_status, "pending_verification")
        version = place.latest_version()
        metadata = version.source_metadata
        self.assertEqual(metadata["input_version"], dataset.key)
        self.assertEqual(metadata["tags"], ["历史"])
        self.assertEqual(metadata["tags_status"], "known")
        classification = metadata["provenance"]["tag_classification"]
        self.assertEqual(classification["taxonomy_key"], "REAL-DS-CS-INTEREST/2026-10-30.2")
        self.assertTrue(classification["not_official"])
        self.assertTrue(classification["not_satisfaction_measure"])
        self.assertIn("历史", classification["taxonomy_definitions"])
        self.assertTrue(classification["evidence_urls"])
        self.assertEqual(metadata["provenance"]["position"]["source_object"], "way/466202947")
        self.assertGreater(metadata["provenance"]["road_anchor"]["snap_distance_m"], 0)

        old_place.refresh_from_db()
        old_v1 = PlaceVersion.objects.get(place=old_place, version_no=1)
        new_v2 = PlaceVersion.objects.get(place=old_place, version_no=2)
        self.assertEqual(old_v1.source_metadata, old_snapshot)
        self.assertEqual(old_place.dataset.key, dataset.key)
        self.assertEqual(new_v2.source_metadata["input_version"], dataset.key)
        geology = Place.objects.get(code="CS-REAL-22").latest_version()
        self.assertEqual(geology.ticket_status, "known")
        self.assertEqual(geology.ticket_cents, 0)
        self.assertEqual(geology.source_metadata["version"]["ticket_value_kind"], "known_reference")
        geology_tags = geology.source_metadata["provenance"]["tag_classification"]
        self.assertIn("https://edu.rednet.cn/m/content/646043/66/16305087.html", geology_tags["evidence_urls"])
        public_place = Place.objects.get(code="CS-REAL-07").latest_version()
        self.assertEqual(public_place.source_metadata["provenance"]["position"]["source_kind"], "public_reference_coordinate")
        self.assertEqual(TransportLeg.objects.count(), len(matrix["pairs"]))
        self.assertEqual(Place.objects.filter(dataset=dataset).count(), 25)

    def test_current_activity_weekday_windows_are_not_promoted_to_a_single_interval(self):
        resources = rd.load_resources(V4_CANDIDATE)
        node = next(item for item in resources["nodes"] if item["code"] == "CS-REAL-01")
        snapshot = rd.compile_snapshot(
            {"version": resources["version"], "nodes": [node]},
            empty_matrix(),
            on_date="2026-10-30",
        )
        compiled = snapshot["nodes"][0]
        self.assertEqual(compiled["open_window_status"], "pending_source")
        self.assertEqual(compiled["open_windows"], [])
        self.assertIsNone(compiled["last_entry_sod"])
        self.assertIn("活动期", compiled["window_review_note"])
        self.assertIn("不能作为全年规则", compiled["window_review_note"])

    def test_yuelu_season_windows_and_cutoffs_resolve_on_the_same_date(self):
        resources = rd.load_resources(V4_CANDIDATE)
        node = next(item for item in resources["nodes"] if item["code"] == "CS-REAL-24")

        def compile_on(date_value):
            snapshot = rd.compile_snapshot(
                {"version": resources["version"], "nodes": [node]},
                empty_matrix(),
                on_date=date_value,
            )
            return snapshot["nodes"][0]

        october = compile_on("2026-10-30")
        self.assertEqual(october["open_window_status"], "known")
        self.assertEqual(october["open_windows"][0]["open_start_sod"], 7 * 3600 + 50 * 60)
        self.assertEqual(october["open_windows"][0]["open_end_sod"], 18 * 3600)
        self.assertEqual(october["last_sale_sod"], 17 * 3600 + 30 * 60)
        self.assertEqual(october["last_entry_sod"], 17 * 3600 + 40 * 60)
        self.assertIn("停止入院", october["last_entry_display"])

        november = compile_on("2026-11-15")
        self.assertEqual(november["open_window_status"], "known")
        self.assertEqual(november["open_windows"][0]["open_end_sod"], 17 * 3600 + 30 * 60)
        self.assertEqual(november["last_sale_sod"], 17 * 3600)
        self.assertEqual(november["last_entry_sod"], 17 * 3600 + 10 * 60)
        self.assertNotEqual(october["last_entry_sod"], november["last_entry_sod"])

    def test_real_tags_must_visit_fixed_origin_rest_and_explicit_booking_run_offline(self):
        snapshot = json.loads(V4_SNAPSHOT.read_text(encoding="utf-8"))
        raw = rd.search_input_from_snapshot(
            snapshot,
            codes=["CS-REAL-04", "CS-REAL-21", "CS-REAL-23"],
            date=DATE,
            depart_sod=9 * 3600,
            deadline_sod=18 * 3600,
            budget_cents=10000,
            must_visit=["CS-REAL-21"],
            interest_tags=["历史"],
            origin_id=ORIGIN,
            rest_ids=[ORIGIN],
            rest_intervals=[{"start_sod": 9 * 3600, "end_sod": 9 * 3600 + 1800, "label": "固定休息：研究预设起点"}],
            confirmed_reservation_ids=["CS-REAL-04", "CS-REAL-21", "CS-REAL-23"],
        )
        self.assertEqual(raw["reservation_ids"], ["CS-REAL-04", "CS-REAL-21", "CS-REAL-23"])
        self.assertEqual(raw["applied_rest_ids"], [ORIGIN])
        self.assertEqual(raw["adapter_conflicts"], [])
        self.assertEqual(raw["node_blocks"], [])
        self.assertEqual(raw["searchable_ids"], ["CS-REAL-04", "CS-REAL-21", "CS-REAL-23"])
        search = input_from_dict({key: value for key, value in raw.items() if key != "excluded"})

        evaluator = RouteEvaluator(search)
        direct = evaluator.evaluate(("CS-REAL-21", "CS-REAL-23"))
        self.assertTrue(direct.formally_passed)
        self.assertEqual(direct.interest_score, 2)
        self.assertEqual(direct.result.paid_total_cents, 0)
        self.assertTrue(any(segment.kind == "rest" and segment.node_id == ORIGIN for segment in direct.result.segments))
        self.assertTrue(any(line.matched_tags == ("历史",) for line in direct.result.interest_lines))
        self.assertEqual(direct.result.dataset_note, "统一核算只使用调用方提供的显式快照；不读取实时景点、票价或交通数据。结果反映该快照中的数据和规则，不代表实时状态。")

        run = run_measured_search(
            search,
            SearchParams(population=8, max_generations=4, max_submissions=40, wall_clock_limit_seconds=5.0),
            seed=20261030,
        )
        outcome = run.outcome
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.stop_reason, "generations_exhausted")
        self.assertIsNotNone(outcome.best_evaluation)
        self.assertTrue(outcome.best_evaluation.formally_passed)
        self.assertEqual(outcome.best_evaluation.interest_score, 3)
        self.assertEqual(outcome.counts["submissions"], 32)
        self.assertEqual(outcome.counts["calculations"], 9)
        self.assertEqual(outcome.counts["cache_hits"], 23)
        self.assertEqual(outcome.counts["final_verifications"], 1)
