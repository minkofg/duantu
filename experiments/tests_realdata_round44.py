# -*- coding: utf-8 -*-
"""第 44 轮新增回归：版本一致 / 季节时窗与停售语义 / 预约范围 / 位置身份 / 桥接（测试库）。"""

from __future__ import annotations

import copy
import json
from io import StringIO
from tempfile import TemporaryDirectory
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from catalog.models import CatalogDataset, CatalogState, Place, PlaceVersion, TransportLeg
from catalog.rules import closure_reason
from experiments import realdata as rd
from experiments.realdata_testkit import fake_matrix

REVIEW_CANDIDATE = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段/真实景点资料-20261030-审查修订候选.json')


def _review_resources() -> dict:
    return rd.load_resources(REVIEW_CANDIDATE)


def _empty_matrix() -> dict:
    return {
        "pairs": [],
        "unknown_pairs": [],
        "nodes": [],
        "generated_on": "2026-10-30",
        "engine": rd.OSRM_ENGINE_NOTE,
    }


class CompileVersionTests(TestCase):
    """task 1：编译产物版本必须跟随**输入**版本。"""

    def test_dataset_key_follows_input_version(self):
        resources = {
            "version": "REAL-DS-TEST/9.9.9-probe",
            "nodes": [
                {
                    "code": "X-1",
                    "name": "X",
                    "kind": "attraction",
                    "position": {"status": "unknown", "unknown_reason": "n/a"},
                }
            ],
        }
        snapshot = rd.compile_snapshot(resources, _empty_matrix())
        self.assertEqual(snapshot["dataset"]["key"], "REAL-DS-TEST/9.9.9-probe")
        self.assertEqual(snapshot["input_version"], "REAL-DS-TEST/9.9.9-probe")
        self.assertNotEqual(snapshot["dataset"]["key"], rd.RESOURCE_VERSION)

    def test_two_different_input_versions_do_not_share_a_key(self):
        base = {"nodes": []}
        first = rd.compile_snapshot({**base, "version": "V-A"}, _empty_matrix())
        second = rd.compile_snapshot({**base, "version": "V-B"}, _empty_matrix())
        self.assertEqual(first["dataset"]["key"], "V-A")
        self.assertEqual(second["dataset"]["key"], "V-B")
        self.assertNotEqual(first["dataset"]["key"], second["dataset"]["key"])

    def test_review_candidate_compiles_with_its_own_key(self):
        resources = _review_resources()
        snapshot = rd.compile_snapshot(resources, _empty_matrix(), on_date="2026-10-30")
        self.assertEqual(snapshot["dataset"]["key"], resources["version"])
        self.assertEqual(snapshot["dataset"]["key"], "REAL-DS-CS/2026-10-30.3-review")


class SeasonWindowTests(TestCase):
    """task 2：季节时窗按适用日期解析；停售与停止入园分开；不猜季节。"""

    def setUp(self):
        self.nodes = {n["code"]: n for n in _review_resources()["nodes"]}

    def _resolved(self, code, on_date):
        snapshot = rd.compile_snapshot(
            {"version": "V", "nodes": [self.nodes[code]]}, _empty_matrix(), on_date=on_date
        )
        return snapshot["nodes"][0]

    def test_two_seasons_with_explicit_ranges_resolve_by_date(self):
        summer = self._resolved("CS-REAL-19", "2026-07-15")
        winter = self._resolved("CS-REAL-19", "2026-10-30")
        self.assertEqual(summer["open_window_status"], "known")
        self.assertEqual(winter["open_window_status"], "known")
        self.assertEqual(summer["open_windows"][0]["open_end_sod"], 17 * 3600 + 30 * 60)
        self.assertEqual(summer["last_entry_sod"], 17 * 3600)
        self.assertEqual(summer["last_entry_status"], "known")
        self.assertEqual(winter["open_windows"][0]["open_end_sod"], 17 * 3600)
        self.assertEqual(winter["last_entry_sod"], 16 * 3600 + 30 * 60)
        self.assertNotEqual(
            summer["open_windows"][0]["open_end_sod"], winter["open_windows"][0]["open_end_sod"]
        )
        self.assertEqual(summer["window_boundary_source"], "explicit_in_source")

    def test_seasons_without_boundaries_stay_pending_not_first_time_pair(self):
        node = self._resolved("CS-REAL-02", "2026-10-30")
        self.assertEqual(node["open_window_status"], "pending_source")
        self.assertEqual(node["open_windows"], [])
        self.assertTrue(node["open_window_pending_reason"])
        # 不得把第一组时间（09:00—17:30）当作机器值
        self.assertNotIn(
            [9 * 3600, 17 * 3600 + 30 * 60],
            [[item["open_start_sod"], item["open_end_sod"]] for item in node["open_windows"]],
        )

    def test_stop_sale_is_not_stop_entry_and_unmapped_seasons_stay_pending(self):
        parsed = rd.parse_cutoffs(
            "夏季16:00停止售票、17:30停止进场；冬季16:00停止售票、17:00停止进场"
        )
        self.assertEqual({item["sod"] for item in parsed["sales"]}, {16 * 3600})
        self.assertEqual({item["sod"] for item in parsed["entries"]}, {17 * 3600, 17 * 3600 + 30 * 60})
        node = self._resolved("CS-REAL-03", "2026-10-30")
        self.assertIsNone(node["last_sale_sod"])
        self.assertIsNone(node["last_entry_sod"])
        self.assertEqual(node["last_entry_status"], "pending_source")

    def test_seasonal_entry_cutoff_without_date_boundary_stays_pending(self):
        node = self._resolved("CS-REAL-15", "2026-10-30")
        self.assertEqual(node["open_window_status"], "pending_source")
        self.assertIsNone(node["last_entry_sod"])
        self.assertEqual(node["last_entry_status"], "pending_source")

    def test_retracted_activity_window_is_not_promoted_outside_its_scope(self):
        node = self._resolved("CS-REAL-01", "2026-12-15")
        self.assertEqual(node["open_window_status"], "pending_source")
        self.assertEqual(node["open_windows"], [])
        self.assertIsNone(node["last_entry_sod"])
        self.assertIn("活动期", node["window_note"])

    def test_cutoff_keywords_work_before_or_after_the_time(self):
        parsed = rd.parse_cutoffs("停止入馆17:00；16:30停止入馆")
        self.assertEqual([item["sod"] for item in parsed["entries"]], [17 * 3600, 16 * 3600 + 30 * 60])
        self.assertEqual(parsed["sales"], [])
        self.assertEqual(parsed["unresolved"], [])
        unresolved = rd.parse_cutoffs("入馆截止 17:00")
        self.assertTrue(unresolved["unresolved"])

    def test_all_day_text_is_not_infinite_opening(self):
        node = self._resolved("CS-REAL-06", "2026-10-30")
        self.assertEqual(node["open_window_status"], "unknown")
        self.assertEqual(node["open_windows"], [])

    def test_calendar_closed_days_are_preserved(self):
        node = self._resolved("CS-REAL-04", "2026-10-30")
        self.assertIn("周一", node["closed_days"])


class ReservationScopeTests(TestCase):
    """task 3：团队讲解≠个人预约；居民政策≠普通游客；冲突留未知；收费展馆≠整区票。"""

    def setUp(self):
        self.snapshot = rd.compile_snapshot(
            _review_resources(), _empty_matrix(), on_date="2026-10-30"
        )
        self.nodes = {n["code"]: n for n in self.snapshot["nodes"]}

    def test_team_lecture_and_resident_policy_do_not_become_known(self):
        for code in ("CS-REAL-05", "CS-REAL-09", "CS-REAL-17", "CS-REAL-15"):
            with self.subTest(code=code):
                self.assertIsNone(self.nodes[code]["requires_reservation"])
        # 三处**来源冲突**必须留有审查说明
        for code in ("CS-REAL-05", "CS-REAL-09", "CS-REAL-17"):
            with self.subTest(code=code):
                self.assertTrue(self.nodes[code]["reservation_review_note"])

    def test_confirmed_venue_keeps_known_reservation(self):
        self.assertIs(self.nodes["CS-REAL-04"]["requires_reservation"], True)
        self.assertIs(self.nodes["CS-REAL-19"]["requires_reservation"], False)

    def test_paid_hall_price_is_not_the_area_base_ticket(self):
        node = self.nodes["CS-REAL-09"]
        self.assertIsNone(node["ticket_price_cents"])
        self.assertEqual(node["ticket_price_status"], "unknown")
        self.assertIn("visit_scope", node["ticket_value_kind"])
        self.assertIn("32", node["ticket_review_note"])

    def test_research_visit_duration_is_marked_as_model_parameter(self):
        for code, node in self.nodes.items():
            if node["kind"] == "origin_research_preset":
                continue
            self.assertEqual(node["visit_duration_status"], "researcher_model_parameter")
            self.assertGreater(node["visit_duration_seconds"], 0)
        origin = self.nodes["CS-START-PRESET-01"]
        self.assertEqual(origin["visit_duration_status"], "not_applicable")
        self.assertIsNone(origin["visit_duration_seconds"])


class PositionIdentityTests(TestCase):
    """task 4：公交站不得当场馆；修订位置必须保留。"""

    def setUp(self):
        self.resources = _review_resources()
        self.nodes = {n["code"]: n for n in self.resources["nodes"]}

    def test_corrected_positions_are_not_bus_stops(self):
        expected = {
            "CS-REAL-05": "way/656179368",
            "CS-REAL-10": "Q59255587",
            "CS-REAL-11": "Q16868484",
            "CS-REAL-15": "Q28973127",
        }
        for code, ref in expected.items():
            with self.subTest(code=code):
                position = self.nodes[code]["position"]
                self.assertEqual(position["source_object"], ref)
                self.assertNotIn("14156608816", position["source_object"])
                self.assertEqual(position["status"], "known")

    def test_rejected_bus_stop_objects_are_recorded(self):
        rejected = {
            item["code"]: item["rejected_position"]["source_object"]
            for item in self.resources["position_identity_review"]
        }
        self.assertEqual(rejected["CS-REAL-05"], "node/14156608816")
        self.assertEqual(rejected["CS-REAL-10"], "node/13989454634")

    def test_seven_nodes_still_lack_position(self):
        unknown = [
            code
            for code, node in self.nodes.items()
            if node.get("kind") != "origin_research_preset"
            and node["position"]["status"] != "known"
        ]
        self.assertEqual(
            sorted(unknown),
            ["CS-REAL-06", "CS-REAL-07", "CS-REAL-08", "CS-REAL-13", "CS-REAL-16", "CS-REAL-18", "CS-REAL-19"],
        )


class BridgeToCatalogTests(TestCase):
    """task 6：编译产物→catalog 记录（测试库）→统一核算输入。"""

    def setUp(self):
        resources = _review_resources()
        base = rd.compile_snapshot(resources, _empty_matrix(), on_date="2026-10-30")
        # 用**测试矩阵**补齐道路落点与路段：验证桥接结构，不依赖现场路况
        for node in resources["nodes"]:
            if (node.get("position") or {}).get("status") == "known":
                node["road_anchor"] = {
                    "lon": node["position"]["lon"],
                    "lat": node["position"]["lat"],
                    "snap_distance_m": 0.0,
                    "road_name": "",
                    "source_kind": "test-anchor",
                    "note": "测试落点，非真实吸附",
                }
        self.resources = resources
        self.snapshot = rd.compile_snapshot(
            resources, fake_matrix(base), on_date="2026-10-30"
        )

    def test_catalog_records_shape_covers_version_fields(self):
        records = rd.catalog_records(self.snapshot)
        self.assertEqual(records["dataset"]["key"], self.snapshot["dataset"]["key"])
        self.assertFalse(records["dataset"]["planning_ready"])
        self.assertEqual(len(records["places"]), len(self.snapshot["nodes"]))
        for place in records["places"]:
            self.assertFalse(place["enabled"], "本轮不得启用")
            self.assertFalse(place["planning_allowed"])
            for key in rd.CATALOG_VERSION_KEYS:
                self.assertIn(key, place["version"])

    def test_real_import_command_consumes_records_and_appends_immutable_versions(self):
        records = rd.catalog_records(self.snapshot)
        with TemporaryDirectory() as temp_dir:
            candidate_path = Path(temp_dir) / "compiled-catalog.json"
            candidate_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf8")
            output = StringIO()
            before_places = Place.objects.count()
            before_versions = PlaceVersion.objects.count()
            preview_output = StringIO()
            call_command("import_real_catalog", path=str(candidate_path), stdout=preview_output)
            self.assertIn("compiled_catalog_records", preview_output.getvalue())
            self.assertEqual(Place.objects.count(), before_places)
            self.assertEqual(PlaceVersion.objects.count(), before_versions)
            call_command("import_real_catalog", path=str(candidate_path), apply=True, stdout=output)

            dataset = CatalogDataset.objects.get(key="REAL-DS-CS/2026-10-30.3-review")
            self.assertFalse(dataset.is_synthetic)
            self.assertFalse(dataset.planning_ready)
            self.assertEqual(dataset.source_metadata["input_version"], records["input_version"])
            self.assertEqual(Place.objects.count(), len(records["places"]))
            self.assertEqual(TransportLeg.objects.count(), len(records["legs"]))

            museum = Place.objects.get(code="CS-REAL-04")
            self.assertFalse(museum.is_enabled)
            self.assertFalse(museum.planning_allowed)
            first = museum.latest_version()
            record = next(row for row in records["places"] if row["code"] == "CS-REAL-04")
            self.assertEqual(first.closure_rules["weekday_closed"], [1])
            self.assertEqual(first.last_entry_sod, 16 * 3600)
            self.assertEqual(
                first.source_metadata["version"]["ticket_type_scope"],
                record["version"]["ticket_type_scope"],
            )
            self.assertEqual(
                first.source_metadata["provenance"]["unknown_fields"],
                record["provenance"]["unknown_fields"],
            )
            self.assertIn("闭馆", closure_reason(
                closure_rules=first.closure_rules,
                place_name=museum.name,
                trip_date="2026-11-02",
            ))

            unknown_reservation = Place.objects.get(code="CS-REAL-05").latest_version()
            self.assertFalse(unknown_reservation.requires_reservation)
            self.assertEqual(unknown_reservation.requires_reservation_status, "unknown")
            self.assertIsNone(
                unknown_reservation.source_metadata["version"]["requires_reservation"]
            )
            position_refs = {
                row["code"]: row["provenance"]["position"]["source_object"]
                for row in records["places"]
                if row["code"] in {"CS-REAL-05", "CS-REAL-10", "CS-REAL-11", "CS-REAL-15"}
            }
            self.assertEqual(
                position_refs,
                {
                    "CS-REAL-05": "way/656179368",
                    "CS-REAL-10": "Q59255587",
                    "CS-REAL-11": "Q16868484",
                    "CS-REAL-15": "Q28973127",
                },
            )
            self.assertGreater(
                TransportLeg.objects.filter(from_place__code="CS-START-PRESET-01").first().distance_m,
                0,
            )

            first_snapshot = copy.deepcopy(first.source_metadata)
            successor = copy.deepcopy(records)
            successor_key = "REAL-DS-CS/2026-10-30.4-test"
            successor["input_version"] = successor_key
            successor["dataset"]["key"] = successor_key
            for row in successor["places"]:
                row["provenance"]["input_version"] = successor_key
            successor_museum = next(
                row for row in successor["places"] if row["code"] == "CS-REAL-04"
            )
            successor_museum["version"]["ticket_price_cents"] = 100
            successor_path = Path(temp_dir) / "successor-catalog.json"
            successor_path.write_text(json.dumps(successor, ensure_ascii=False), encoding="utf8")
            call_command("import_real_catalog", path=str(successor_path), apply=True, stdout=StringIO())

            original = Place.objects.get(code="CS-REAL-04").versions.get(version_no=1)
            latest = Place.objects.get(code="CS-REAL-04").latest_version()
            self.assertEqual(original.ticket_cents, 0)
            self.assertEqual(original.source_metadata, first_snapshot)
            self.assertEqual(latest.version_no, 2)
            self.assertEqual(latest.ticket_cents, 100)
            self.assertEqual(latest.source_metadata["input_version"], successor_key)
            self.assertEqual(Place.objects.get(code="CS-REAL-04").dataset.key, successor_key)

    def test_search_input_bridge_produces_clean_candidate_set(self):
        search_input = rd.search_input_from_snapshot(self.snapshot)
        self.assertEqual(search_input["dataset_note"], self.snapshot["dataset"]["key"])
        self.assertTrue(search_input["candidate_ids"])
        codes = {node["node_id"] for node in search_input["nodes"]}
        self.assertIn(search_input["origin_id"], codes)
        for item in search_input["excluded"]:
            self.assertTrue(item["reason"])
        for leg in search_input["legs"]:
            self.assertIn(leg["from_node_id"], codes)
            self.assertIn(leg["to_node_id"], codes)
            self.assertGreater(leg["seconds"], 0)

    def test_search_input_round_trips_through_the_existing_schema(self):
        """桥接字典必须能被既有 `input_from_dict`/`input_to_dict` 无损往返（契约级证明）。"""

        from routesearch import input_from_dict, input_to_dict

        search_input = rd.search_input_from_snapshot(
            self.snapshot, interest_tags=["历史", "自然"]
        )
        payload = {key: value for key, value in search_input.items() if key != "excluded"}
        restored = input_to_dict(input_from_dict(payload))
        self.assertEqual(restored["candidate_ids"], search_input["candidate_ids"])
        self.assertEqual(restored["origin_id"], search_input["origin_id"])
        self.assertEqual(restored["dataset_note"], search_input["dataset_note"])
        self.assertEqual(
            sorted(
                (leg["from_node_id"], leg["to_node_id"], leg["seconds"])
                for leg in restored["legs"]
            ),
            sorted(
                (leg["from_node_id"], leg["to_node_id"], leg["seconds"])
                for leg in search_input["legs"]
            ),
        )
        self.assertEqual(
            {node["node_id"] for node in restored["nodes"]},
            {node["node_id"] for node in search_input["nodes"]},
        )

    def test_search_input_preserves_unavailable_must_visit_and_reports_conflict(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        raw = rd.search_input_from_snapshot(
            self.snapshot,
            must_visit=["CS-REAL-09"],
            confirmed_reservation_ids=["CS-REAL-04"],
        )
        self.assertEqual(raw["must_visit_ids"], ["CS-REAL-09"])
        self.assertIn("CS-REAL-09", raw["candidate_ids"])
        self.assertNotIn("CS-REAL-09", raw["searchable_ids"])
        self.assertTrue(any(item["code"] == "MUST_VISIT_UNAVAILABLE" for item in raw["adapter_conflicts"]))
        evaluation = RouteEvaluator(input_from_dict(raw)).evaluate(("CS-REAL-04",))
        self.assertTrue(any("CS-REAL-09" in item.message for item in evaluation.result.conflicts))

    def test_reservation_confirmation_is_user_supplied_only(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        no_confirmation = rd.search_input_from_snapshot(
            self.snapshot, codes=["CS-REAL-04"]
        )
        self.assertEqual(no_confirmation["reservation_ids"], [])
        missing = RouteEvaluator(input_from_dict(no_confirmation)).evaluate(("CS-REAL-04",))
        self.assertTrue(any("用户尚未确认预约" in item.message for item in missing.result.conflicts))

        confirmed = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-REAL-04"],
            confirmed_reservation_ids=["CS-REAL-04"],
        )
        self.assertEqual(confirmed["reservation_ids"], ["CS-REAL-04"])
        accepted = RouteEvaluator(input_from_dict(confirmed)).evaluate(("CS-REAL-04",))
        self.assertFalse(any("用户尚未确认预约" in item.message for item in accepted.result.conflicts))

    def test_unknown_reservation_is_a_structured_node_block(self):
        raw = rd.search_input_from_snapshot(self.snapshot, interest_tags=["历史"])
        blocks = [
            conflict
            for node_id, conflict in raw["node_blocks"]
            if node_id == "CS-REAL-05"
        ]
        self.assertTrue(any(item["code"] == "RESERVATION_REQUIREMENT_UNKNOWN" for item in blocks))
        self.assertEqual(raw["reservation_ids"], [])

    def test_must_visit_injection_participates_in_interest_tag_completeness(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        request = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-START-PRESET-01"],
            must_visit=["CS-REAL-10"],
            interest_tags=["历史"],
        )
        self.assertEqual(request["candidate_ids"], ["CS-REAL-10"])
        self.assertEqual(request["must_visit_ids"], ["CS-REAL-10"])
        self.assertTrue(
            any(item["code"] == "INTEREST_TAGS_UNAVAILABLE" for item in request["adapter_conflicts"])
        )
        unavailable = RouteEvaluator(input_from_dict(request)).evaluate(("CS-REAL-10",))
        self.assertFalse(unavailable.formally_passed)
        self.assertEqual(unavailable.interest_score, 0)

        known_snapshot = copy.deepcopy(self.snapshot)
        injected = next(node for node in known_snapshot["nodes"] if node["code"] == "CS-REAL-10")
        injected["tags"] = ["历史"]
        injected["tags_status"] = "known"
        known_request = rd.search_input_from_snapshot(
            known_snapshot,
            codes=["CS-START-PRESET-01"],
            must_visit=["CS-REAL-10"],
            interest_tags=["历史"],
        )
        scored = RouteEvaluator(input_from_dict(known_request)).evaluate(("CS-REAL-10",))
        self.assertTrue(scored.formally_passed)
        self.assertEqual(scored.interest_score, 1)

    def test_snapshot_date_mismatch_blocks_reuse_and_same_date_still_works(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        def snapshot_for(applicable_date):
            base = rd.compile_snapshot(
                self.resources, _empty_matrix(), on_date=applicable_date
            )
            return rd.compile_snapshot(
                self.resources, fake_matrix(base), on_date=applicable_date
            )

        summer_snapshot = snapshot_for("2026-07-15")
        summer_nodes = {node["code"]: node for node in summer_snapshot["nodes"]}
        self.assertEqual(summer_nodes["CS-REAL-19"]["last_entry_sod"], 17 * 3600)

        mismatched = rd.search_input_from_snapshot(
            summer_snapshot,
            codes=["CS-REAL-10"],
            date="2026-12-15",
        )
        conflict = next(
            item for item in mismatched["adapter_conflicts"]
            if item["code"] == "APPLICABLE_DATE_MISMATCH"
        )
        self.assertEqual(conflict["compiled_date"], "2026-07-15")
        self.assertEqual(conflict["requested_date"], "2026-12-15")
        blocked = RouteEvaluator(input_from_dict(mismatched)).evaluate(("CS-REAL-10",))
        self.assertFalse(blocked.formally_passed)
        self.assertTrue(
            any(item["code"] == "APPLICABLE_DATE_MISMATCH" for item in blocked.adapter_conflicts)
        )

        same_date = rd.search_input_from_snapshot(
            summer_snapshot,
            codes=["CS-REAL-10"],
            date="2026-07-15",
        )
        self.assertFalse(
            any(item["code"] == "APPLICABLE_DATE_MISMATCH" for item in same_date["adapter_conflicts"])
        )
        self.assertTrue(
            RouteEvaluator(input_from_dict(same_date)).evaluate(("CS-REAL-10",)).formally_passed
        )

        implicit_date = rd.search_input_from_snapshot(
            summer_snapshot,
            codes=["CS-REAL-10"],
        )
        self.assertEqual(implicit_date["date"], "2026-07-15")
        self.assertFalse(
            any(item["code"] == "APPLICABLE_DATE_MISMATCH" for item in implicit_date["adapter_conflicts"])
        )

        winter_snapshot = snapshot_for("2026-12-15")
        winter_nodes = {node["code"]: node for node in winter_snapshot["nodes"]}
        self.assertEqual(winter_nodes["CS-REAL-19"]["last_entry_sod"], 16 * 3600 + 30 * 60)

    def test_cutoff_displays_keep_sale_entry_and_raw_source_through_catalog_consumer(self):
        resources = copy.deepcopy(self.resources)
        museum = next(node for node in resources["nodes"] if node["code"] == "CS-REAL-04")
        museum["window"]["last_entry_sod"] = None
        museum["window"]["last_entry_display"] = "16:00 停止售票；16:30 停止入馆"
        base = rd.compile_snapshot(resources, _empty_matrix(), on_date="2026-10-30")
        snapshot = rd.compile_snapshot(
            resources, fake_matrix(base), on_date="2026-10-30"
        )
        records = rd.catalog_records(snapshot)
        record = next(item for item in records["places"] if item["code"] == "CS-REAL-04")
        self.assertEqual(record["version"]["last_sale_sod"], 16 * 3600)
        self.assertEqual(record["version"]["last_entry_sod"], 16 * 3600 + 30 * 60)
        self.assertEqual(record["version"]["last_sale_display"], "16:00 停止售票")
        self.assertEqual(record["version"]["last_entry_display"], "16:30 停止入馆")
        self.assertEqual(
            record["version"]["last_cutoff_source_display"],
            "16:00 停止售票；16:30 停止入馆",
        )

        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cutoff-records.json"
            path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf8")
            call_command(
                "import_real_catalog",
                path=str(path),
                apply=True,
                stdout=StringIO(),
            )
        imported = Place.objects.get(code="CS-REAL-04").latest_version().source_metadata["version"]
        self.assertEqual(imported["last_sale_display"], "16:00 停止售票")
        self.assertEqual(imported["last_entry_display"], "16:30 停止入馆")
        self.assertEqual(
            imported["last_cutoff_source_display"],
            "16:00 停止售票；16:30 停止入馆",
        )
    def test_must_visit_injection_is_included_in_interest_tag_completeness(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        request = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-START-PRESET-01"],
            must_visit=["CS-REAL-10"],
            interest_tags=["历史"],
        )
        self.assertEqual(request["candidate_ids"], ["CS-REAL-10"])
        self.assertEqual(request["must_visit_ids"], ["CS-REAL-10"])
        self.assertTrue(
            any(item["code"] == "INTEREST_TAGS_UNAVAILABLE" for item in request["adapter_conflicts"])
        )
        unavailable = RouteEvaluator(input_from_dict(request)).evaluate(("CS-REAL-10",))
        self.assertFalse(unavailable.formally_passed)

        known_snapshot = copy.deepcopy(self.snapshot)
        injected = next(node for node in known_snapshot["nodes"] if node["code"] == "CS-REAL-10")
        injected["tags"] = ["历史"]
        injected["tags_status"] = "known"
        known_request = rd.search_input_from_snapshot(
            known_snapshot,
            codes=["CS-START-PRESET-01"],
            must_visit=["CS-REAL-10"],
            interest_tags=["历史"],
        )
        scored = RouteEvaluator(input_from_dict(known_request)).evaluate(("CS-REAL-10",))
        self.assertTrue(scored.formally_passed)
        self.assertEqual(scored.interest_score, 1)
    def test_interest_tags_are_scored_or_unknown_metadata_blocks_the_route(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        unknown = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-REAL-04"],
            interest_tags=["历史"],
            confirmed_reservation_ids=["CS-REAL-04"],
        )
        unknown_eval = RouteEvaluator(input_from_dict(unknown)).evaluate(("CS-REAL-04",))
        self.assertTrue(
            any(item["code"] == "INTEREST_TAGS_UNAVAILABLE" for item in unknown_eval.adapter_conflicts)
        )
        self.assertFalse(unknown_eval.formally_passed)

        tagged_snapshot = copy.deepcopy(self.snapshot)
        museum = next(node for node in tagged_snapshot["nodes"] if node["code"] == "CS-REAL-04")
        museum["tags"] = ["历史"]
        museum["tags_status"] = "known"
        tagged = rd.search_input_from_snapshot(
            tagged_snapshot,
            codes=["CS-REAL-04"],
            interest_tags=["历史"],
            confirmed_reservation_ids=["CS-REAL-04"],
        )
        scored = RouteEvaluator(input_from_dict(tagged)).evaluate(("CS-REAL-04",))
        self.assertEqual(scored.interest_score, 1)
        self.assertEqual(scored.result.interest_lines[0].matched_tags, ("历史",))

    def test_snapshot_date_mismatch_blocks_reuse_and_same_date_still_works(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        base = rd.compile_snapshot(
            self.resources, _empty_matrix(), on_date="2026-07-15"
        )
        summer_snapshot = rd.compile_snapshot(
            self.resources, fake_matrix(base), on_date="2026-07-15"
        )
        summer_nodes = {node["code"]: node for node in summer_snapshot["nodes"]}
        self.assertEqual(summer_nodes["CS-REAL-19"]["last_entry_sod"], 17 * 3600)

        mismatched = rd.search_input_from_snapshot(
            summer_snapshot, codes=["CS-REAL-10"], date="2026-12-15"
        )
        conflict = next(
            item for item in mismatched["adapter_conflicts"]
            if item["code"] == "APPLICABLE_DATE_MISMATCH"
        )
        self.assertEqual(conflict["compiled_date"], "2026-07-15")
        self.assertEqual(conflict["requested_date"], "2026-12-15")
        blocked = RouteEvaluator(input_from_dict(mismatched)).evaluate(("CS-REAL-10",))
        self.assertFalse(blocked.formally_passed)
        self.assertTrue(
            any(item["code"] == "APPLICABLE_DATE_MISMATCH" for item in blocked.adapter_conflicts)
        )

        same_date = rd.search_input_from_snapshot(
            summer_snapshot, codes=["CS-REAL-10"], date="2026-07-15"
        )
        same_eval = RouteEvaluator(input_from_dict(same_date)).evaluate(("CS-REAL-10",))
        self.assertFalse(
            any(item["code"] == "APPLICABLE_DATE_MISMATCH" for item in same_date["adapter_conflicts"])
        )
        self.assertTrue(same_eval.formally_passed)

        implicit_date = rd.search_input_from_snapshot(
            summer_snapshot, codes=["CS-REAL-10"]
        )
        self.assertEqual(implicit_date["date"], "2026-07-15")
        self.assertTrue(
            RouteEvaluator(input_from_dict(implicit_date)).evaluate(("CS-REAL-10",)).formally_passed
        )

        winter_base = rd.compile_snapshot(
            self.resources, _empty_matrix(), on_date="2026-12-15"
        )
        winter_snapshot = rd.compile_snapshot(
            self.resources, fake_matrix(winter_base), on_date="2026-12-15"
        )
        winter_nodes = {node["code"]: node for node in winter_snapshot["nodes"]}
        self.assertEqual(winter_nodes["CS-REAL-19"]["last_entry_sod"], 16 * 3600 + 30 * 60)

    def test_selected_cutoff_displays_and_raw_source_survive_catalog_consumer(self):
        resources = copy.deepcopy(self.resources)
        museum = next(node for node in resources["nodes"] if node["code"] == "CS-REAL-04")
        museum["window"]["last_entry_sod"] = None
        museum["window"]["last_entry_display"] = "16:00 停止售票；16:30 停止入馆"
        base = rd.compile_snapshot(resources, _empty_matrix(), on_date="2026-10-30")
        snapshot = rd.compile_snapshot(
            resources, fake_matrix(base), on_date="2026-10-30"
        )
        records = rd.catalog_records(snapshot)
        record = next(item for item in records["places"] if item["code"] == "CS-REAL-04")
        self.assertEqual(record["version"]["last_sale_sod"], 16 * 3600)
        self.assertEqual(record["version"]["last_entry_sod"], 16 * 3600 + 30 * 60)
        self.assertEqual(record["version"]["last_sale_display"], "16:00 停止售票")
        self.assertEqual(record["version"]["last_entry_display"], "16:30 停止入馆")
        self.assertEqual(
            record["version"]["last_cutoff_source_display"],
            "16:00 停止售票；16:30 停止入馆",
        )

        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cutoff-records.json"
            path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf8")
            call_command(
                "import_real_catalog",
                path=str(path),
                apply=True,
                stdout=StringIO(),
            )
        imported = (
            Place.objects.get(code="CS-REAL-04")
            .latest_version()
            .source_metadata["version"]
        )
        self.assertEqual(imported["last_sale_display"], "16:00 停止售票")
        self.assertEqual(imported["last_entry_display"], "16:30 停止入馆")
        self.assertEqual(
            imported["last_cutoff_source_display"],
            "16:00 停止售票；16:30 停止入馆",
        )
    def test_rest_ids_and_intervals_reach_existing_rest_contract(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        raw = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-REAL-04"],
            rest_ids=["CS-START-PRESET-01"],
            rest_intervals=[{"start_sod": 9 * 3600, "end_sod": 10 * 3600, "label": "固定休息"}],
            confirmed_reservation_ids=["CS-REAL-04"],
            depart_sod=9 * 3600,
            deadline_sod=19 * 3600,
        )
        self.assertEqual(raw["applied_rest_ids"], ["CS-START-PRESET-01"])
        parsed = input_from_dict(raw)
        origin = next(node for node in parsed.nodes if node.node_id == "CS-START-PRESET-01")
        museum = next(node for node in parsed.nodes if node.node_id == "CS-REAL-04")
        self.assertTrue(origin.rest_allowed)
        self.assertFalse(museum.rest_allowed)
        self.assertEqual(len(parsed.rest_intervals), 1)
        evaluation = RouteEvaluator(parsed).evaluate(("CS-REAL-04",))
        self.assertTrue(
            any(segment.kind == "rest" for segment in evaluation.result.segments),
            [item.message for item in evaluation.result.conflicts],
        )

    def test_node_upper_bounds_filter_zero_and_report_effective_unique_visit_limit(self):
        zero = rd.search_input_from_snapshot(
            self.snapshot, codes=["CS-REAL-04"], node_upper_bounds={"CS-REAL-04": 0}
        )
        self.assertNotIn("CS-REAL-04", zero["searchable_ids"])
        self.assertEqual(zero["applied_node_upper_bounds"], {"CS-REAL-04": 0})
        self.assertTrue(any("上限为 0" in item["reason"] for item in zero["excluded"]))

        one = rd.search_input_from_snapshot(
            self.snapshot, codes=["CS-REAL-04"], node_upper_bounds={"CS-REAL-04": 1}
        )
        self.assertIn("CS-REAL-04", one["searchable_ids"])
        self.assertEqual(one["applied_node_upper_bounds"], {"CS-REAL-04": 1})

    def test_closed_date_blocks_selected_node_in_the_route_input(self):
        from routesearch import input_from_dict
        from routesearch.evaluate import RouteEvaluator

        raw = rd.search_input_from_snapshot(
            self.snapshot,
            codes=["CS-REAL-04"],
            date="2026-11-02",
            confirmed_reservation_ids=["CS-REAL-04"],
        )
        self.assertNotIn("CS-REAL-04", raw["searchable_ids"])
        self.assertTrue(
            any(code == "CS-REAL-04" and item["code"] == "CLOSED_ON_DATE" for code, item in raw["node_blocks"])
        )
        evaluation = RouteEvaluator(input_from_dict(raw)).evaluate(("CS-REAL-04",))
        self.assertTrue(any(item["code"] == "CLOSED_ON_DATE" for item in evaluation.adapter_conflicts))

    def test_unified_calc_consumes_bridged_input_and_classifies_outcome(self):
        """真实调用一次统一核算：必须给出**分类结果**，不能崩在输入上。

        未找到可行解时如实记录原因（不把「跑起来了」当成功）。
        """

        from routesearch import run_measured_search

        from experiments import tasks as task_defs

        search_input = rd.search_input_from_snapshot(
            self.snapshot, interest_tags=["历史", "自然"]
        )
        self.assertTrue(search_input["candidate_ids"])
        run = run_measured_search(
            _search_input_object(search_input), task_defs.PARAMS, seed=20261025
        )
        outcome = run.outcome
        counts = outcome.as_dict().get("counts") or {}
        self.assertEqual(counts.get("errors", 0), 0, "核算过程不得出现错误")
        self.assertIn(
            outcome.stop_reason,
            {"complete", "no_feasible", "budget_exhausted", "wall_clock"},
            f"未知的非成功原因：{outcome.stop_reason}",
        )
        if not outcome.succeeded:
            self.assertIsNone(outcome.best)


def _search_input_object(search_input: dict):
    """把桥接字典变成 `routesearch` 的 SearchInput（复用既有解析，不重写业务规则）。"""

    from routesearch import input_from_dict

    return input_from_dict(search_input)
