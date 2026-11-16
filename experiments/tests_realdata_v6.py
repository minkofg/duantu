from __future__ import annotations

import json
from pathlib import Path

from django.test import SimpleTestCase

from experiments import realdata as rd

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V6_CANDIDATE = DOCS / "真实景点资料-20261030.6-review.json"
V6_MATRIX = DOCS / "REAL-DS-CS-2026-10-30.6-review-有向交通矩阵.json"
V6_SNAPSHOT = DOCS / "REAL-DS-CS-2026-10-30.6-review-编译快照.json"
V6_STATS = DOCS / "REAL-DS-CS-2026-10-30.6-review-字段缺项与规划统计.json"
TEST_DATE = "2026-10-30"
ORIGIN = "CS-START-PRESET-01"
NEW_CODES = ("CS-REAL-25", "CS-REAL-26", "CS-REAL-27", "CS-REAL-28", "CS-REAL-29", "CS-REAL-30")


class RealDataV6ProjectionTests(SimpleTestCase):
    def setUp(self):
        self.resources = rd.load_resources(V6_CANDIDATE)
        self.matrix = json.loads(V6_MATRIX.read_text(encoding="utf-8"))
        self.snapshot = json.loads(V6_SNAPSHOT.read_text(encoding="utf-8"))
        self.stats = json.loads(V6_STATS.read_text(encoding="utf-8"))

    def test_current_date_compiles_twenty_members_from_versioned_inputs(self):
        self.assertEqual(self.resources["version"], "REAL-DS-CS/2026-10-30.6-review")
        self.assertEqual(self.matrix["generated_on"], TEST_DATE)
        self.assertEqual(len(self.matrix["nodes"]), 29)
        self.assertEqual(len(self.matrix["pairs"]) + len(self.matrix["unknown_pairs"]), 29 * 28)
        self.assertEqual(len(self.matrix["pairs"]), 812)
        self.assertEqual(self.matrix["unknown_pairs"], [])

        snapshot = self.snapshot
        self.assertEqual(snapshot["dataset"]["applicable_date"], TEST_DATE)
        search_input = rd.search_input_from_snapshot(
            snapshot,
            codes=[node["code"] for node in self.resources["nodes"] if node.get("kind") != rd.START_NODE_KIND],
            date=TEST_DATE,
            origin_id=ORIGIN,
        )
        self.assertEqual(len(search_input["searchable_ids"]), 20)
        self.assertEqual(len(self.stats["field_calculable_codes"]), 20)
        self.assertEqual(set(search_input["searchable_ids"]), set(self.stats["field_calculable_codes"]))
        self.assertTrue(set(NEW_CODES) <= set(search_input["searchable_ids"]))
        self.assertFalse(self.stats["anchor_failures"])

    def test_six_new_records_keep_sources_tags_and_cutoffs_separate(self):
        snapshot = self.snapshot
        nodes = {node["code"]: node for node in snapshot["nodes"]}
        record_map = {row["code"]: row for row in rd.catalog_records(snapshot)["places"]}

        for code in NEW_CODES:
            with self.subTest(code=code):
                source = next(node for node in self.resources["nodes"] if node["code"] == code)
                self.assertEqual(source["position"]["status"], "known")
                self.assertTrue(source["position"]["source_url"].startswith("https://www.openstreetmap.org/"))
                self.assertEqual(source["tags_status"], "known")
                self.assertTrue(source["tags"])
                self.assertEqual(source["tag_classification"]["not_official"], True)
                self.assertEqual(source["tag_classification"]["not_satisfaction_measure"], True)
                projected = record_map[code]
                self.assertFalse(projected["planning_allowed"])
                self.assertEqual(
                    len(projected["provenance"]["window_resolution_input"]["weekday_windows"]), 1
                )
                self.assertEqual(nodes[code]["window_applicable_date"], TEST_DATE)
                self.assertEqual(nodes[code]["open_window_status"], "known")

        yuelu = nodes["CS-REAL-30"]
        self.assertIsNone(yuelu["last_entry_sod"])
        self.assertEqual(yuelu["last_entry_status"], "unknown")
        self.assertIn("停止入园时间", next(n for n in self.resources["nodes"] if n["code"] == "CS-REAL-30")["unknown_fields"])
        island = record_map["CS-REAL-29"]
        self.assertEqual(island["version"]["requires_reservation_status"], "known")
        self.assertTrue(island["version"]["requires_reservation"])
        self.assertEqual(nodes["CS-REAL-29"]["last_entry_sod"], 22 * 3600)
        island_source = next(node for node in self.resources["nodes"] if node["code"] == "CS-REAL-29")
        self.assertIn("节日", island_source["conflicts"][0])
        self.assertEqual(island_source["window"]["weekday_windows"][0]["last_entry_sod"], 22 * 3600)

    def test_new_weekday_rules_do_not_leak_to_other_dates(self):
        snapshot = rd.compile_snapshot(self.resources, self.matrix, on_date="2026-11-15")
        nodes = {node["code"]: node for node in snapshot["nodes"]}
        for code in NEW_CODES:
            with self.subTest(code=code):
                self.assertEqual(nodes[code]["open_window_status"], "pending_source")
                self.assertEqual(nodes[code]["open_windows"], [])
                self.assertIsNone(nodes[code]["last_entry_sod"])

