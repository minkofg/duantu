from __future__ import annotations

import copy
import json
from pathlib import Path

from django.test import SimpleTestCase

from experiments import realdata as rd

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V6_CANDIDATE = DOCS / "真实景点资料-20261030.6-review.json"
V7_CANDIDATE = DOCS / "真实景点资料-20261031.7.1-review.json"
V7_MATRIX = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-有向交通矩阵.json"
V7_SNAPSHOT = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-编译快照.json"
V7_PREVIEW = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json"
V7_STATS = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-字段缺项与规划统计.json"
ORIGIN = "CS-START-PRESET-01"
DATES = ("2026-10-31", "2026-11-01", "2026-11-02", "2026-11-15")
NEW_CODES = (
    "CS-REAL-25",
    "CS-REAL-26",
    "CS-REAL-27",
    "CS-REAL-28",
    "CS-REAL-29",
    "CS-REAL-30",
    "CS-REAL-32",
)


class RealDataV7ProjectionTests(SimpleTestCase):
    def setUp(self):
        self.v6 = rd.load_resources(V6_CANDIDATE)
        self.resources = rd.load_resources(V7_CANDIDATE)
        self.matrix = json.loads(V7_MATRIX.read_text(encoding="utf-8"))
        self.snapshot = json.loads(V7_SNAPSHOT.read_text(encoding="utf-8"))
        self.preview = json.loads(V7_PREVIEW.read_text(encoding="utf-8"))
        self.stats = json.loads(V7_STATS.read_text(encoding="utf-8"))
        self.by_source = {node["code"]: node for node in self.resources["nodes"]}
        self.by_compiled = {node["code"]: node for node in self.snapshot["nodes"]}

    def _resources_with_saved_anchors(self):
        resources = copy.deepcopy(self.resources)
        anchors = self.matrix["node_anchors"]
        for node in resources["nodes"]:
            if node["code"] in anchors:
                node["road_anchor"] = dict(anchors[node["code"]])
        return resources

    def test_weekday_rules_are_recurring_without_invented_date_bounds(self):
        expected = {
            "CS-REAL-25": ("weekly_regular", 9 * 3600, 17 * 3600, 16 * 3600 + 30 * 60),
            "CS-REAL-26": ("weekly_regular", 9 * 3600, 17 * 3600, 16 * 3600 + 30 * 60),
            "CS-REAL-27": ("weekly_regular", 9 * 3600 + 30 * 60, 17 * 3600 + 30 * 60, 17 * 3600),
            "CS-REAL-28": ("weekly_regular", 10 * 3600, 18 * 3600, 17 * 3600 + 30 * 60),
            "CS-REAL-30": ("daily_regular", 6 * 3600, 22 * 3600, None),
            "CS-REAL-32": ("daily_regular", 6 * 3600 + 30 * 60, 22 * 3600, None),
        }
        for code, (scope, open_start, open_end, last_entry) in expected.items():
            with self.subTest(code=code):
                raw_rules = self.by_source[code]["window"]["weekday_windows"]
                self.assertEqual(self.by_source[code]["window"]["schedule_scope"], scope)
                self.assertTrue(raw_rules)
                for rule in raw_rules:
                    self.assertNotIn("start_date", rule)
                    self.assertNotIn("end_date", rule)
                for date_value in DATES:
                    resolved = rd.resolve_window(self.by_source[code], on_date=date_value)
                    if code in {"CS-REAL-26", "CS-REAL-27", "CS-REAL-28"} and date_value == "2026-11-02":
                        self.assertEqual(resolved["status"], "pending_source")
                        self.assertEqual(resolved["windows"], [])
                        continue
                    self.assertEqual(resolved["status"], "known")
                    self.assertEqual(resolved["windows"][0]["open_start_sod"], open_start)
                    self.assertEqual(resolved["windows"][0]["open_end_sod"], open_end)
                    self.assertEqual(resolved["last_entry_sod"], last_entry)
                    self.assertIn(scope, resolved["boundary_source"])

    def test_v6_finite_weekday_rules_and_v7_activity_scope_remain_distinct(self):
        old_25 = next(node for node in self.v6["nodes"] if node["code"] == "CS-REAL-25")
        self.assertEqual(rd.resolve_window(old_25, on_date="2026-11-15")["status"], "pending_source")

        old_01 = next(node for node in self.v6["nodes"] if node["code"] == "CS-REAL-01")
        new_01 = self.by_source["CS-REAL-01"]
        for date_value in ("2026-10-31", "2026-11-01", "2026-11-02", "2026-11-15"):
            with self.subTest(date=date_value):
                old = rd.resolve_window(old_01, on_date=date_value)
                new = rd.resolve_window(new_01, on_date=date_value)
                self.assertEqual(new["status"], old["status"])
                self.assertEqual(new["windows"], old["windows"])
                self.assertEqual(new.get("last_entry_sod"), old.get("last_entry_sod"))
        self.assertEqual(rd.resolve_window(new_01, on_date="2026-11-15")["status"], "pending_source")

        old_24 = next(node for node in self.v6["nodes"] if node["code"] == "CS-REAL-24")
        new_24 = self.by_source["CS-REAL-24"]
        for date_value in DATES:
            with self.subTest(code="CS-REAL-24", date=date_value):
                old = rd.resolve_window(old_24, on_date=date_value)
                new = rd.resolve_window(new_24, on_date=date_value)
                self.assertEqual((new["status"], new["windows"], new.get("last_entry_sod")),
                                 (old["status"], old["windows"], old.get("last_entry_sod")))

    def test_self_drive_exclusion_and_catalog_provenance_survive_projection(self):
        island = self.by_source["CS-REAL-29"]
        self.assertEqual(island["position"]["status"], "known")
        self.assertEqual(island["position"]["source_object"], "node/3741318540")
        self.assertEqual(island["self_drive_eligibility"]["status"], "excluded")
        self.assertNotIn("CS-REAL-29", self.matrix["nodes"])
        self.assertNotIn("CS-REAL-31", self.matrix["nodes"])
        self.assertIn("CS-REAL-32", self.matrix["nodes"])
        self.assertEqual(len(self.matrix["nodes"]), 29)
        self.assertEqual(len(self.matrix["pairs"]), 29 * 28)
        self.assertEqual(self.matrix["unknown_pairs"], [])

        record_map = {row["code"]: row for row in self.preview["places"]}
        provenance = record_map["CS-REAL-29"]["provenance"]
        self.assertEqual(provenance["self_drive_eligibility"]["status"], "excluded")
        self.assertIn("车辆通行预约", provenance["self_drive_eligibility"]["reason"])
        self.assertEqual(
            provenance["window_resolution_input"]["weekday_windows"][0]["weekdays"],
            [1, 2, 3, 4, 5, 6, 7],
        )
        new_version = record_map["CS-REAL-32"]["version"]
        self.assertEqual(new_version["ticket_price_cents"], 0)
        self.assertIn("公共园区", new_version["ticket_type_scope"])
        self.assertFalse(new_version["requires_reservation"])
        self.assertEqual(new_version["requires_reservation_status"], "known")

        self.assertIn("Q15909796", json.dumps(provenance := record_map["CS-REAL-32"]["provenance"], ensure_ascii=False))
        self.assertIn("schedule_scope", provenance["window_resolution_input"])
        duplicate_provenance = record_map["CS-REAL-31"]["provenance"]["duplicate_identity"]
        self.assertEqual(duplicate_provenance["status"], "duplicate")
        self.assertEqual(duplicate_provenance["duplicate_of"], "CS-REAL-04")
        self.assertFalse(duplicate_provenance["count_as_distinct_venue"])
        self.assertFalse(record_map["CS-REAL-31"]["enabled"])
        self.assertFalse(record_map["CS-REAL-31"]["planning_allowed"])
        park_rule = record_map["CS-REAL-32"]["provenance"]["window_resolution_input"]
        self.assertEqual(park_rule["schedule_scope"], "daily_regular")
        self.assertEqual(park_rule["weekday_windows"][0]["weekdays"], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(record_map["CS-REAL-32"]["tags_status"], "known")
        self.assertEqual(record_map["CS-REAL-32"]["version"]["rest_allowed_status"], "unknown")
        xie_rules = record_map["CS-REAL-28"]["version"]["closure_rules"]
        self.assertEqual(xie_rules["closed_dates"], ["2026-10-08"])

    def test_official_single_day_closure_is_date_scoped_then_normal_hours_resume(self):
        resources = self._resources_with_saved_anchors()
        for date_value, expected_closed in (("2026-10-08", True), ("2026-10-09", False)):
            with self.subTest(date=date_value):
                snapshot = rd.compile_snapshot(resources, self.matrix, on_date=date_value)
                bridged = rd.search_input_from_snapshot(
                    snapshot,
                    codes=["CS-REAL-28"],
                    date=date_value,
                    origin_id=ORIGIN,
                    must_visit=["CS-REAL-28"],
                    confirmed_reservation_ids=["CS-REAL-28"],
                )
                node = next(item for item in snapshot["nodes"] if item["code"] == "CS-REAL-28")
                self.assertEqual(node["open_window_status"], "known")
                closed = any(
                    node_id == "CS-REAL-28" and block["code"] == "CLOSED_ON_DATE"
                    for node_id, block in bridged["node_blocks"]
                )
                self.assertEqual(closed, expected_closed)
                if expected_closed:
                    self.assertNotIn("CS-REAL-28", bridged["searchable_ids"])
                else:
                    self.assertIn("CS-REAL-28", bridged["searchable_ids"])
                    self.assertEqual(node["last_entry_sod"], 17 * 3600 + 30 * 60)

    def test_duplicate_31_is_audited_but_not_counted_or_searchable(self):
        duplicate = self.by_source["CS-REAL-31"]
        self.assertEqual(duplicate["duplicate_identity"]["duplicate_of"], "CS-REAL-04")
        self.assertFalse(duplicate["duplicate_identity"]["count_as_distinct_venue"])
        self.assertEqual(self.stats["unique_venue_count"], 31)
        self.assertEqual(self.stats["duplicate_identity_codes"], ["CS-REAL-31"])
        members = self.stats["field_calculable_codes_on_source_date"]
        self.assertEqual(len(members), 20)
        self.assertIn("CS-REAL-04", members)
        self.assertIn("CS-REAL-32", members)
        self.assertNotIn("CS-REAL-31", members)

        resources = self._resources_with_saved_anchors()
        snapshot = rd.compile_snapshot(resources, self.matrix, on_date="2026-10-31")
        bridged = rd.search_input_from_snapshot(
            snapshot,
            codes=["CS-REAL-04", "CS-REAL-31"],
            date="2026-10-31",
            origin_id=ORIGIN,
            must_visit=["CS-REAL-04", "CS-REAL-31"],
            confirmed_reservation_ids=["CS-REAL-04", "CS-REAL-31"],
        )
        self.assertIn("CS-REAL-04", bridged["searchable_ids"])
        self.assertNotIn("CS-REAL-31", bridged["searchable_ids"])
        self.assertTrue(any(
            node_id == "CS-REAL-31" and block["code"] == "SELF_DRIVE_ACCESS_UNSUPPORTED"
            for node_id, block in bridged["node_blocks"]
        ))

    def test_date_specific_searchable_counts_exclude_island_and_show_closures(self):
        all_attractions = [node["code"] for node in self.resources["nodes"] if node["kind"] != rd.START_NODE_KIND]
        expected_counts = {
            "2026-10-31": 20,
            "2026-11-01": 20,
            "2026-11-02": 11,
            "2026-11-15": 19,
        }
        for date_value, expected_count in expected_counts.items():
            with self.subTest(date=date_value):
                snapshot = rd.compile_snapshot(self._resources_with_saved_anchors(), self.matrix, on_date=date_value)
                bridged = rd.search_input_from_snapshot(snapshot, codes=all_attractions, date=date_value, origin_id=ORIGIN)
                self.assertEqual(len(bridged["searchable_ids"]), expected_count)
                self.assertNotIn("CS-REAL-29", bridged["searchable_ids"])
                self.assertNotIn("CS-REAL-31", bridged["searchable_ids"])
                self.assertIn("CS-REAL-32", bridged["searchable_ids"])
                self.assertTrue(any(block["code"] == "SELF_DRIVE_ACCESS_UNSUPPORTED"
                                    for _node_id, block in bridged["node_blocks"]))
                if date_value == "2026-11-02":
                    self.assertTrue(any(block["code"] == "CLOSED_ON_DATE" and node_id == "CS-REAL-26"
                                        for node_id, block in bridged["node_blocks"]))
                if date_value == "2026-11-15":
                    node01 = next(node for node in snapshot["nodes"] if node["code"] == "CS-REAL-01")
                    self.assertEqual(node01["open_window_status"], "pending_source")
                    self.assertEqual(node01["open_windows"], [])

    def test_official_xie_zilong_single_day_closure_is_not_spread_to_next_day(self):
        resources = self._resources_with_saved_anchors()
        codes = ["CS-REAL-28"]
        for date_value, should_be_closed in (("2026-10-08", True), ("2026-10-09", False)):
            with self.subTest(date=date_value):
                snapshot = rd.compile_snapshot(resources, self.matrix, on_date=date_value)
                bridged = rd.search_input_from_snapshot(
                    snapshot,
                    codes=codes,
                    date=date_value,
                    origin_id=ORIGIN,
                    must_visit=codes,
                    confirmed_reservation_ids=codes,
                )
                node = next(item for item in snapshot["nodes"] if item["code"] == "CS-REAL-28")
                self.assertEqual(node["open_window_status"], "known")
                closed = any(
                    node_id == "CS-REAL-28" and block["code"] == "CLOSED_ON_DATE"
                    for node_id, block in bridged["node_blocks"]
                )
                self.assertEqual(closed, should_be_closed)
                self.assertEqual("CS-REAL-28" in bridged["searchable_ids"], not should_be_closed)

