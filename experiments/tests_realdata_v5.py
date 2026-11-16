from __future__ import annotations

import copy
from pathlib import Path

from django.test import SimpleTestCase

from experiments import realdata as rd

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V4_PATH = DOCS / "真实景点资料-20261030.4-review.json"
V5_PATH = DOCS / "真实景点资料-20261030.5-review.json"
EMPTY_MATRIX = {"pairs": [], "unknown_pairs": [], "nodes": [], "generated_on": "2026-10-30", "engine": rd.OSRM_ENGINE_NOTE}


class WeekdayWindowResolutionTests(SimpleTestCase):
    def setUp(self):
        self.v5 = rd.load_resources(V5_PATH)
        self.node = next(item for item in self.v5["nodes"] if item["code"] == "CS-REAL-01")

    def _compiled(self, date_value, node=None):
        source = copy.deepcopy(node or self.node)
        snapshot = rd.compile_snapshot(
            {"version": self.v5["version"], "nodes": [source]},
            EMPTY_MATRIX,
            on_date=date_value,
        )
        return snapshot, snapshot["nodes"][0]

    def test_two_weekday_schedules_and_activity_boundaries_resolve(self):
        cases = [
            ("2026-10-12", 22 * 3600, 21 * 3600),
            ("2026-10-30", 22 * 3600 + 1800, 21 * 3600 + 1800),
            ("2026-11-08", 22 * 3600 + 1800, 21 * 3600 + 1800),
        ]
        for date_value, close, last_entry in cases:
            with self.subTest(date=date_value):
                _, node = self._compiled(date_value)
                self.assertEqual(node["open_window_status"], "known")
                self.assertEqual(node["open_windows"][0]["open_start_sod"], 9 * 3600)
                self.assertEqual(node["open_windows"][0]["open_end_sod"], close)
                self.assertEqual(node["last_entry_sod"], last_entry)
                self.assertEqual(node["window_applicable_date"], date_value)
                self.assertEqual(node["window_boundary_source"], "structured_weekday_date_range")

    def test_outside_activity_year_and_day_range_stays_pending(self):
        for date_value in ("2026-10-09", "2026-11-09", "2027-10-30"):
            with self.subTest(date=date_value):
                _, node = self._compiled(date_value)
                self.assertEqual(node["open_window_status"], "pending_source")
                self.assertEqual(node["open_windows"], [])
                self.assertIsNone(node["last_entry_sod"])

    def test_weekday_rule_overrides_a_stale_single_window_fast_path(self):
        stale = copy.deepcopy(self.node)
        stale["window"]["status"] = "known"
        stale["window"]["windows"] = [{"open_start_sod": 9 * 3600, "open_end_sod": 22 * 3600, "label": "stale"}]
        _, compiled = self._compiled("2026-10-30", stale)
        self.assertEqual(compiled["open_windows"][0]["open_end_sod"], 22 * 3600 + 1800)
        self.assertEqual(compiled["last_entry_sod"], 21 * 3600 + 1800)

    def test_raw_weekday_source_survives_catalog_projection(self):
        snapshot, _ = self._compiled("2026-10-30")
        records = rd.catalog_records(snapshot)
        row = next(item for item in records["places"] if item["code"] == "CS-REAL-01")
        rules = row["provenance"]["window_resolution_input"]["weekday_windows"]
        self.assertEqual(len(rules), 2)
        self.assertEqual(row["provenance"]["window_applicable_date"], "2026-10-30")

    def test_accepted_v4_candidate_remains_unchanged_and_pending_for_cs01(self):
        v4 = rd.load_resources(V4_PATH)
        node = next(item for item in v4["nodes"] if item["code"] == "CS-REAL-01")
        self.assertNotIn("weekday_windows", node["window"])
        resolved = rd.resolve_window(node, on_date="2026-10-30")
        self.assertEqual(resolved["status"], "pending_source")
        self.assertEqual(resolved["windows"], [])