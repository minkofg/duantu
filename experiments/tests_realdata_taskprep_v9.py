from __future__ import annotations

from django.test import SimpleTestCase

from experiments import FORMAL_MODE_READY
from experiments.formal import FormalDependencyError, bindings_from_freeze, dependency_rows, formal_entry
from experiments.realdata_taskprep_v9 import (
    DATASET_KEY,
    SOURCE_DATE,
    _preflight_result,
    build_preparation,
)
from routesearch import input_from_dict, input_to_dict


class RealDataTaskPreparationV9Tests(SimpleTestCase):
    """Offline task binding and input correctness; no DB writes, provider or GA."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bundle = build_preparation()
        cls.rows = cls.bundle["task_rows"]
        cls.bindings = {row["task_binding"]["task_id"]: row["task_binding"] for row in cls.rows}

    def test_v8_scope_and_v7_1_date_remain_narrow(self):
        manifest = self.bundle["manifest"]
        self.assertEqual(manifest["source_dataset"]["key"], DATASET_KEY)
        self.assertEqual(manifest["source_dataset"]["applicable_date"], SOURCE_DATE)
        self.assertFalse(manifest["source_dataset"]["source_planning_ready"])
        self.assertEqual(manifest["selected_member_count"], 20)
        self.assertFalse(manifest["registered_formal_experiment"])
        self.assertEqual(manifest["candidate_model_requests"], 0)
        self.assertEqual(manifest["task_plan"]["planned_logical_runs"], 200)
        self.assertEqual(manifest["task_plan"]["normal_planned_runs"], 160)
        self.assertEqual(manifest["task_plan"]["fault_planned_runs"], 40)
        self.assertEqual(manifest["task_plan"]["search_params"], {
            "population": 80,
            "elites": 2,
            "tournament_size": 3,
            "crossover_rate": 0.8,
            "mutation_rate": 0.2,
            "max_generations": 60,
            "max_submissions": 4000,
            "wall_clock_limit_seconds": 5.0,
        })
        selected = {code for row in self.rows for code in row["task_binding"]["input_snapshot"]["candidate_ids"]}
        self.assertNotIn("CS-REAL-29", selected)
        self.assertNotIn("CS-REAL-31", selected)

    def test_t01_to_t10_keep_original_ids_and_strata(self):
        self.assertEqual(len(self.rows), 10)
        self.assertEqual(len(self.bindings), 10)
        ids = list(self.bindings)
        self.assertEqual([task_id.split("-")[0] for task_id in ids], [f"T{i:02d}" for i in range(1, 11)])
        strata = [row["task_binding"]["stratum"] for row in self.rows]
        self.assertEqual(strata.count("initial_normal"), 6)
        self.assertEqual(strata.count("remaining_normal"), 2)
        self.assertEqual(strata.count("fault"), 2)
        self.assertEqual(
            [row["task_binding"]["fault_injected"] for row in self.rows],
            [False] * 8 + [True, True],
        )

    def test_taskbinding_and_input_snapshot_round_trip_through_existing_recovery_api(self):
        for row in self.rows:
            serialized = row["task_binding"]
            recovered = bindings_from_freeze({"inputs": [serialized]})[serialized["task_id"]]
            self.assertEqual(recovered.as_dict(), serialized)
            input_snapshot = serialized["input_snapshot"]
            self.assertEqual(input_to_dict(input_from_dict(input_snapshot)), input_snapshot)

        preparation_snapshot = {
            "snapshot_kind": "offline_preparation_bindings_not_formal_freeze",
            "formal_registered": False,
            "formal_digest_obligation": "not_implemented",
            "inputs": [row["task_binding"] for row in self.rows],
        }
        self.assertNotEqual(preparation_snapshot["snapshot_kind"], "formal_step1_freeze")
        restored = bindings_from_freeze(preparation_snapshot)
        self.assertEqual(set(restored), set(self.bindings))

    def test_only_t06_has_the_date_bound_user_reservation_assumption(self):
        for task_id, binding in self.bindings.items():
            ids = binding["input_snapshot"]["reservation_ids"]
            self.assertEqual(ids, ["CS-REAL-26"] if task_id.startswith("T06-") else [])
            self.assertEqual(binding["input_snapshot"]["date"], SOURCE_DATE)
        t06 = next(row for row in self.rows if row["task_binding"]["task_id"].startswith("T06-"))
        self.assertFalse(t06["manual_expectation"]["assumed_reservation_confirmation"]["is_online_booking"])
        self.assertEqual(t06["manual_expectation"]["assumed_reservation_confirmation"]["date"], SOURCE_DATE)

    def test_fixed_rest_is_only_at_origin_and_does_not_block_unknown_venue_rest(self):
        t05 = next(row for row in self.rows if row["task_binding"]["task_id"].startswith("T05-"))
        binding = t05["task_binding"]
        self.assertEqual(t05["adapter_context"]["requested_rest_ids"], ["CS-START-PRESET-01"])
        self.assertEqual(t05["adapter_context"]["applied_rest_ids"], ["CS-START-PRESET-01"])
        self.assertEqual(binding["input_snapshot"]["rest_intervals"], [
            {"start_sod": 32400, "end_sod": 34200, "label": "研究预设起点固定休息"}
        ])
        park = next(n for n in binding["input_snapshot"]["nodes"] if n["node_id"] == "CS-REAL-32")
        self.assertFalse(park["rest_allowed"])
        self.assertNotIn("REST_PERMISSION_UNKNOWN", [x.get("code") for x in binding["input_snapshot"]["adapter_conflicts"]])

    def test_remaining_execution_cut_and_return_only_are_self_consistent(self):
        t07 = self.bindings["T07-remaining-normal"]["input_snapshot"]
        self.assertEqual(t07["mode"], "remaining")
        self.assertEqual(t07["execution"]["current_sod"], t07["execution"]["visits"][-1]["leave_sod"])
        self.assertEqual(t07["execution"]["current_location_id"], "CS-REAL-01")
        self.assertEqual(t07["searchable_ids"], ["CS-REAL-08"])
        self.assertNotIn("CS-REAL-01", t07["searchable_ids"])
        self.assertEqual(t07["execution"]["payments"], [
            {"node_id": "CS-REAL-01", "amount": {"status": "known", "cents": 20000}}
        ])

        t08 = self.bindings["T08-remaining-return-only"]["input_snapshot"]
        self.assertEqual(t08["mode"], "remaining")
        self.assertEqual(t08["execution"]["current_sod"], t08["execution"]["visits"][-1]["leave_sod"])
        self.assertEqual(t08["execution"]["current_location_id"], "CS-REAL-08")
        self.assertIsNone(t08["execution"]["current_activity"])
        self.assertEqual(t08["searchable_ids"], [])
        self.assertEqual(t08["candidate_ids"], [])
        self.assertEqual(t08["must_visit_ids"], [])
        self.assertEqual(sum(item["amount"]["cents"] for item in t08["execution"]["payments"]), 28000)

    def test_faults_are_isolated_task_copies_with_specific_points(self):
        t09 = self.bindings["T09-initial-missing-transport"]
        self.assertTrue(t09["fault_injected"])
        self.assertEqual(t09["fault_point"]["from_node_id"], "CS-REAL-32")
        self.assertEqual(t09["fault_point"]["to_node_id"], "CS-REAL-01")
        self.assertTrue(t09["fault_point"]["removed_from_task_copy_only"])
        pair = ("CS-REAL-32", "CS-REAL-01")
        self.assertFalse(any((leg["from_node_id"], leg["to_node_id"]) == pair for leg in t09["input_snapshot"]["legs"]))
        self.assertEqual(t09["input_snapshot"]["fixed_order"], ["CS-REAL-32"])
        self.assertEqual(t09["input_snapshot"]["must_visit_ids"], ["CS-REAL-32", "CS-REAL-01"])

        t10 = self.bindings["T10-initial-unknown-price"]
        self.assertTrue(t10["fault_injected"])
        self.assertEqual(t10["fault_point"]["node_id"], "CS-REAL-32")
        self.assertTrue(t10["fault_point"]["removed_from_task_copy_only"])
        park = next(n for n in t10["input_snapshot"]["nodes"] if n["node_id"] == "CS-REAL-32")
        self.assertEqual(park["ticket"], {"status": "unknown", "cents": None})
        self.assertNotIn("CS-REAL-29", t10["input_snapshot"]["candidate_ids"])

    def test_unified_reference_prechecks_match_written_independent_expectations(self):
        results = [
            _preflight_result(row, bindings_from_freeze({"inputs": [row["task_binding"]]})[row["task_binding"]["task_id"]])
            for row in self.rows
        ]
        self.assertTrue(all(row["expectation_match"] for row in results), results)
        self.assertTrue(all(row["record_kind"] == "unified_calculation_reference_route_precheck_not_formal_result" for row in results))
        self.assertEqual([row["actual_formally_passed"] for row in results], [True] * 8 + [False, False])
        self.assertIn("MISSING", " ".join(str(item.get("code")) for item in results[8]["conflicts"]))
        self.assertIsNone(results[9]["calculation"]["cumulative_ticket_cents"])

    def test_formal_gate_tracks_v2_freeze_and_waits_for_live_registration(self):
        self.assertFalse(FORMAL_MODE_READY)
        deps = {row["item"]: row for row in dependency_rows()}
        self.assertTrue(any(
            row["ready"] and ("OSM" in item or "OSM" in row["status"])
            for item, row in deps.items()
        ))
        self.assertTrue(deps["冻结完整副本与内容直比"]["ready"])
        self.assertIn("冻结方式修订 v2", deps["冻结完整副本与内容直比"]["note"])
        self.assertTrue(deps["真实模型候选请求与正式记账"]["ready"])
        self.assertFalse(deps["正式批次注册与实际请求"]["ready"])
        with self.assertRaises(FormalDependencyError):
            formal_entry()
