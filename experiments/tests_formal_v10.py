from __future__ import annotations

import json
import io
import csv
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from experiments import formal
from experiments.__main__ import main as experiments_main
from experiments import realdata_taskprep_v9
from planning.models import AiLedger


class FormalV10PipelineTests(TestCase):
    """隔离测试库验证 v9.1 真实 TaskBinding 到正式消费者的短链路。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory(prefix="formal-v10-")
        cls.root = Path(cls._tmp.name)
        cls.preparation = cls.root / "v9.1-preparation"
        realdata_taskprep_v9.write_preparation_package(cls.preparation, revision="v9.1")
        cls.preflight = realdata_taskprep_v9.run_preflight(cls.preparation)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def _register_test_batch(self, batch_id: str):
        return formal.register_real_batch(
            preparation_dir=self.preparation,
            out_root=self.root / "batches",
            request_model="mock-model-v10",
            generation_params={"temperature": 0, "max_tokens": 32},
            isolated_test=True,
            batch_id=batch_id,
        )

    def _scripted_provider(self):
        _, bindings, _ = realdata_taskprep_v9.load_preparation_package(self.preparation)
        scripts = {}
        for task_id, binding in bindings.items():
            search_input = binding.search_input
            order = list(search_input.searchable_must_visit_ids)
            if not order and search_input.searchable_ids:
                order = [search_input.searchable_ids[0]]
            scripts[task_id] = [{"body": {"order": order, "reason": "隔离测试用本地响应"}}]
        return formal.ScriptedProvider(
            scripts,
            served_model="mock-model-v10",
            usage_per_call={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        )

    def test_formal_without_action_refuses_with_next_options(self):
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            code = experiments_main(["formal"])
        self.assertEqual(code, 2)
        self.assertIn("formal register", stderr.getvalue())
        self.assertIn("formal inspect", stderr.getvalue())

    def test_v91_changes_only_jinggang_identity_text(self):
        self.assertTrue(self.preflight["all_expectations_match"])
        task_rows, _, manifest = realdata_taskprep_v9.load_preparation_package(self.preparation)
        self.assertEqual(manifest["preparation_revision"], "v9.1")
        self.assertEqual(len(task_rows), 10)
        self.assertFalse((self.preparation / "development-ga-smoke.json").exists())
        t01 = next(row for row in task_rows if row["task_binding"]["task_id"] == "T01-initial-baseline")
        self.assertIn("长沙市靖港古镇景区", t01["task_binding"]["spec"]["title"])
        self.assertIn("CS-REAL-08（长沙市靖港古镇景区）", t01["task_binding"]["spec"]["expectation"])
        self.assertNotIn("简牍", t01["task_binding"]["spec"]["title"] + t01["task_binding"]["spec"]["expectation"])

        old_dir = realdata_taskprep_v9.DEFAULT_PACKAGE_DIR
        old_rows, _, old_manifest = realdata_taskprep_v9.load_preparation_package(old_dir)
        self.assertEqual(manifest["source_dataset"], old_manifest["source_dataset"])
        # Relocation changes the source-file root, not the matrix or its provenance.
        def local_provenance(value):
            if isinstance(value, dict):
                return {key: local_provenance(item) for key, item in value.items()}
            if isinstance(value, list):
                return [local_provenance(item) for item in value]
            if isinstance(value, str):
                path = value.replace('\\', '/')
                for root in ('D:/ai/gpt-code/毕业设计/', str(realdata_taskprep_v9.DOCS_ROOT.parents[2]).replace('\\', '/') + '/'):
                    if path.startswith(root):
                        return path[len(root):]
            return value
        self.assertEqual(local_provenance(manifest["matrix"]), local_provenance(old_manifest["matrix"]))
        self.assertEqual(
            local_provenance(json.loads((self.preparation / "member-source-basis.json").read_text(encoding="utf8"))),
            local_provenance(json.loads((old_dir / "member-source-basis.json").read_text(encoding="utf8"))),
        )
        old_by_id = {row["task_binding"]["task_id"]: row for row in old_rows}
        for row in task_rows:
            task_id = row["task_binding"]["task_id"]
            old = old_by_id[task_id]
            self.assertEqual(row["task_binding"]["input_snapshot"], old["task_binding"]["input_snapshot"])
            self.assertEqual(row["manual_expectation"], old["manual_expectation"])
            if task_id == "T01-initial-baseline":
                new_spec = dict(row["task_binding"]["spec"])
                old_spec = dict(old["task_binding"]["spec"])
                for key in ("title", "expectation"):
                    new_spec.pop(key)
                    old_spec.pop(key)
                self.assertEqual(new_spec, old_spec)
            else:
                self.assertEqual(row["task_binding"]["spec"], old["task_binding"]["spec"])

    def test_registration_mock_candidate_ab_resume_and_report(self):
        before_ledger = AiLedger.objects.count()
        with patch.object(formal, "real_provider_from_config", side_effect=AssertionError("register/inspect must not read config")):
            registered = self._register_test_batch("v10-pipeline-flow")
            inspected = formal.inspect_formal_batch(Path(registered["batch_dir"]))
        batch_dir = Path(registered["batch_dir"])
        step1 = formal.read_step1(batch_dir)
        self.assertEqual(registered["model_requests"], 0)
        self.assertFalse(registered["budget_reserved"])
        self.assertEqual(inspected["candidate_tasks_pending"], [row["task_id"] for row in step1["inputs"]])
        self.assertEqual(inspected["model_requests"], 0)
        self.assertEqual(step1["freeze_method"]["method"], "full_snapshot_direct_comparison")
        self.assertFalse(step1["source_snapshot"]["digest_or_hash_used"])
        self.assertEqual(step1["digest_obligation"]["status"], "superseded_by_v2_method")
        copied_paths = [row["copy_path"].casefold() for row in step1["source_snapshot"]["files"]]
        self.assertFalse(any(path.endswith((".env", ".sqlite3", ".db", ".pbf")) for path in copied_paths))
        self.assertFalse(any("/.venv/" in f"/{path}" or "/node_modules/" in f"/{path}" for path in copied_paths))
        self.assertIn("python", step1["environment"])
        self.assertIn("Django", step1["environment"]["packages_already_installed"])
        self.assertEqual(step1["rules"]["planned_logical_runs"], 200)
        self.assertEqual(step1["rules"]["main_control_runs"], 160)
        self.assertEqual(step1["rules"]["diagnostic_runs"], 40)
        self.assertEqual(step1["rules"]["groups"]["fixture"], "模型候选初始化（B组）")
        self.assertEqual(step1["model_request"]["requested_model"], "mock-model-v10")

        bindings = formal.bindings_from_freeze(step1)
        t01 = bindings["T01-initial-baseline"]
        saved_provider = formal.ScriptedProvider(
            {"T01-initial-baseline": [{"body": {"order": ["CS-REAL-08"]}}]},
            served_model="mock-model-v10",
            usage_per_call={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        )
        formal.evaluate_candidates(
            binding=t01,
            provider=saved_provider,
            batch_dir=batch_dir,
            candidate_batch_ref=f"{registered['batch_id']}:T01-initial-baseline",
            prompt_stage=formal.CANDIDATE_STAGE,
            requested_model="mock-model-v10",
            generation_params={"temperature": 0, "max_tokens": 32},
            frozen_prompt=step1["prompt"],
            record_label=formal.FORMAL_TEST_LABEL,
        )
        self.assertEqual(saved_provider.calls, 1)
        self.assertFalse((batch_dir / formal.CANDIDATE_BATCH_NAME).exists())
        # 旧批次仅第二步完整、汇总写到一半；T01 必须从原响应恢复。
        (batch_dir / formal.CANDIDATE_BATCH_NAME).write_bytes(b'{"T01-initial-baseline":')

        provider = self._scripted_provider()
        first = formal.run_registered_batch(
            batch_dir,
            provider_factory=lambda: provider,
            limit=2,
            allow_isolated_test=True,
        )
        summary = first["summary"]
        self.assertEqual(summary["denominator"]["planned_logical_runs"], 200)
        self.assertEqual(summary["denominator"]["main_control_runs"], 160)
        self.assertEqual(summary["denominator"]["diagnostic_runs"], 40)
        self.assertEqual(summary["denominator"]["recorded_logical_runs"], 2)
        self.assertEqual(provider.calls, 9)
        self.assertEqual(summary["ai_evaluation"]["task_level_denominator"], 10)
        self.assertEqual(summary["ai_evaluation"]["attempt_level_denominator"], 10)
        self.assertEqual(summary["ai_evaluation"]["usage_totals"]["prompt_tokens"], 10)
        self.assertEqual(summary["ai_evaluation"]["usage_totals"]["total_tokens"], 30)
        self.assertEqual(summary["source_counts"]["mock"], 10)
        self.assertEqual(summary["source_counts"]["live"], 0)

        complete = [row for row in formal.read_records(batch_dir / formal.RUNS_NAME) if row["kind"] == formal.KIND_COMPLETE]
        by_arm = {row["arm_id"]: row for row in complete}
        self.assertEqual(set(by_arm), {"A", "B"})
        self.assertFalse(by_arm["A"]["injected"])
        self.assertTrue(by_arm["B"]["injected"])
        self.assertEqual(by_arm["B"]["group_label"], "模型候选初始化（B组）")
        self.assertEqual(by_arm["B"]["candidate_source"], "model_candidate_initialization")
        candidate_rows = json.loads((batch_dir / formal.CANDIDATE_BATCH_NAME).read_text(encoding="utf8"))
        self.assertEqual(candidate_rows["T01-initial-baseline"]["candidate_source_method"], "model_candidate_initialization")
        report_path = Path(first["report_path"])
        report = report_path.read_text(encoding="utf8")
        self.assertIn("模型候选初始化（B组）", report)
        self.assertIn("mock 10 次", report)
        self.assertNotIn("人工固定候选夹具", report)
        self.assertNotIn("fixture/manual", report)
        with (batch_dir / formal.CSV_NAME).open(encoding="utf8", newline="") as handle:
            csv_rows = list(csv.DictReader(handle))
        b_rows = [row for row in csv_rows if row["group"] == "fixture"]
        self.assertTrue(b_rows)
        self.assertTrue(all(row["group_label"] == "模型候选初始化（B组）" for row in b_rows))
        self.assertNotIn("人工固定候选夹具", (batch_dir / formal.SUMMARY_NAME).read_text(encoding="utf8"))

        saved_candidate_bytes = (batch_dir / formal.CANDIDATE_BATCH_NAME).read_bytes()
        resumed = formal.run_registered_batch(
            batch_dir,
            provider_factory=lambda: self.fail("saved candidate batches must not construct a provider"),
            limit=2,
            allow_isolated_test=True,
        )
        self.assertEqual((batch_dir / formal.CANDIDATE_BATCH_NAME).read_bytes(), saved_candidate_bytes)
        self.assertEqual(resumed["summary"]["this_run"]["executed"], 2)
        self.assertEqual(resumed["summary"]["this_run"]["skipped"], 2)
        self.assertTrue(resumed["summary"]["this_run"]["resumed"])
        self.assertEqual(provider.calls, 9)
        self.assertEqual(AiLedger.objects.count(), before_ledger)

    def test_source_and_input_copy_drift_refuse_resume(self):
        source_batch = self._register_test_batch("v10-source-drift")
        source_dir = Path(source_batch["batch_dir"])
        manifest = json.loads((source_dir / formal.SOURCE_SNAPSHOT_MANIFEST).read_text(encoding="utf8"))
        source_copy = next(row for row in manifest["files"] if row["key"] == "runtime:aiadapter/prompts.py")
        path = source_dir / source_copy["copy_path"]
        path.write_bytes(path.read_bytes() + b"\n# isolated drift\n")
        with self.assertRaisesRegex(formal.FormalDependencyError, "源码/资料与请求前冻结副本内容不同"):
            formal.run_registered_batch(source_dir, provider_factory=lambda: self.fail("must reject before provider"), allow_isolated_test=True)

        input_batch = self._register_test_batch("v10-input-drift")
        input_dir = Path(input_batch["batch_dir"])
        manifest = json.loads((input_dir / formal.SOURCE_SNAPSHOT_MANIFEST).read_text(encoding="utf8"))
        input_copy = next(
            row for row in manifest["files"] if row["key"] == "prepared-input:tasks/T01-initial-baseline.json"
        )
        path = input_dir / input_copy["copy_path"]
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(formal.FormalDependencyError, "源码/资料与请求前冻结副本内容不同"):
            formal.inspect_formal_batch(input_dir)


    def test_interrupted_summary_recovers_saved_responses_without_calls(self):
        registered = self._register_test_batch("v11-interrupted-summary")
        batch = Path(registered["batch_dir"])
        provider = self._scripted_provider()
        formal.run_registered_batch(batch, provider_factory=lambda: provider, limit=0, allow_isolated_test=True)
        step2 = (batch / formal.FREEZE_STEP2_NAME).read_bytes()
        for damaged in (b'', b'{"T01-initial-baseline":'):
            with self.subTest(damaged=damaged):
                (batch / formal.CANDIDATE_BATCH_NAME).write_bytes(damaged)
                with patch.object(formal, "run_one", side_effect=AssertionError("no GA")):
                    result = formal.run_registered_batch(
                        batch, provider_factory=lambda: self.fail("must recover before provider"),
                        limit=0, allow_isolated_test=True)
                self.assertEqual(result["summary"]["source_counts"]["mock"], 10)
                self.assertEqual((batch / formal.FREEZE_STEP2_NAME).read_bytes(), step2)
                self.assertEqual(len(json.loads((batch / formal.CANDIDATE_BATCH_NAME).read_text(encoding="utf8"))), 10)
                self.assertIn(damaged, [p.read_bytes() for p in batch.glob("*.interrupted-*.bin")])
        (batch / formal.CANDIDATE_BATCH_NAME).write_text("{}", encoding="utf8")
        formal.run_registered_batch(batch, provider_factory=lambda: self.fail("task records newer than valid summary"),
                                    limit=0, allow_isolated_test=True)
        (batch / formal.CANDIDATE_BATCH_NAME).unlink()
        formal.run_registered_batch(batch, provider_factory=lambda: self.fail("task records survive missing summary"),
                                    limit=0, allow_isolated_test=True)
        self.assertEqual(provider.calls, 10)

    def test_corrupt_summary_without_evidence_refuses_before_provider(self):
        registered = self._register_test_batch("v11-no-evidence")
        batch = Path(registered["batch_dir"])
        (batch / formal.CANDIDATE_BATCH_NAME).write_bytes(b'{')
        with self.assertRaisesRegex(formal.FormalDependencyError, "缺少必要的第二步记录"):
            formal.run_registered_batch(batch, provider_factory=lambda: self.fail("no provider"), allow_isolated_test=True)
        self.assertEqual((batch / formal.CANDIDATE_BATCH_NAME).read_bytes(), b'{')

    def test_atomic_summary_replace_interruption_keeps_previous_bytes(self):
        with tempfile.TemporaryDirectory() as name:
            batch = Path(name)
            formal._atomic_candidate_json(batch / formal.CANDIDATE_BATCH_NAME, {"saved": True})
            before = (batch / formal.CANDIDATE_BATCH_NAME).read_bytes()
            with patch.object(formal.os, "replace", side_effect=OSError("interrupted before replace")):
                with self.assertRaises(OSError):
                    formal._atomic_candidate_json(batch / formal.CANDIDATE_BATCH_NAME, {"new": True})
            self.assertEqual((batch / formal.CANDIDATE_BATCH_NAME).read_bytes(), before)
            self.assertEqual(list(batch.glob("candidate-*.tmp")), [])

    def test_three_loaded_models_are_frozen_and_drift_rejected_before_execution(self):
        for index, rel in enumerate(("accounts/models.py", "execution/models.py", "sharing/models.py")):
            with self.subTest(source=rel):
                registered = self._register_test_batch(f"v11-model-drift-{index}")
                batch = Path(registered["batch_dir"])
                step1 = formal.read_step1(batch)
                row = next(row for row in step1["source_snapshot"]["files"] if row["key"] == f"runtime:{rel}")
                copy = batch / row["copy_path"]
                self.assertEqual(copy.read_bytes(), Path(row["source_path"]).read_bytes())
                copy.write_bytes(copy.read_bytes() + b"\n# temporary copy drift\n")
                with patch.object(formal, "run_one", side_effect=AssertionError("no GA")):
                    with self.assertRaisesRegex(formal.FormalDependencyError, "源码/资料与请求前冻结副本内容不同"):
                        formal.run_registered_batch(batch, provider_factory=lambda: self.fail("no provider"), allow_isolated_test=True)

    def test_mock_sent_failure_is_mock_and_is_not_retried(self):
        registered = self._register_test_batch("v11-mock-failure")
        batch = Path(registered["batch_dir"])
        provider = self._scripted_provider()
        task_id = "T01-initial-baseline"
        provider.scripts[task_id] = [{"raise": "simulated sent failure"}]
        result = formal.run_registered_batch(batch, provider_factory=lambda: provider, limit=0, allow_isolated_test=True)
        row = next(row for row in formal.read_step2(batch) if row["task_id"] == task_id)
        self.assertEqual(row["status"], "provider_error")
        self.assertEqual(row["source"], "mock")
        self.assertEqual(row["provider_detail"]["transport_source"], "mock")
        self.assertEqual(result["summary"]["source_counts"]["mock"], 10)
        self.assertEqual(result["summary"]["source_counts"]["unknown"], 0)
        original = (batch / formal.FREEZE_STEP2_NAME).read_bytes()
        (batch / formal.CANDIDATE_BATCH_NAME).write_bytes(b'{')
        formal.run_registered_batch(batch, provider_factory=lambda: self.fail("no retry"), limit=0, allow_isolated_test=True)
        self.assertEqual(provider.calls, 10)
        self.assertEqual((batch / formal.FREEZE_STEP2_NAME).read_bytes(), original)

    def test_corrupt_summary_with_incomplete_feedback_evidence_refuses(self):
        registered = self._register_test_batch("v11-feedback-gap")
        batch = Path(registered["batch_dir"])
        step1 = formal.read_step1(batch)
        task_id = "T01-initial-baseline"
        formal.append_after_call(
            batch, task_id=task_id, stage=formal.CANDIDATE_STAGE, attempt=1,
            raw_text='{"order": ["not-allowed"]}', requested_model="mock-model-v10",
            served_model="mock-model-v10", usage=None,
            candidate_batch_ref=f"{step1['batch_id']}:{task_id}", accepted=False,
            status="rejected", failure_category="INVALID_ID", source="mock")
        original = (batch / formal.FREEZE_STEP2_NAME).read_bytes()
        (batch / formal.CANDIDATE_BATCH_NAME).write_bytes(b'{')
        with self.assertRaisesRegex(formal.FormalDependencyError, "缺少必要的第二步记录"):
            formal.run_registered_batch(batch, provider_factory=lambda: self.fail("no request"), allow_isolated_test=True)
        self.assertEqual((batch / formal.FREEZE_STEP2_NAME).read_bytes(), original)

    def _v12_public_config(self):
        from aiadapter.config import AiConfig, PriceTable
        config = AiConfig(model_id="mock-model-v12", price_table=PriceTable(
            version="test-price-v12", source_date="2026-10-26",
            input_micros_per_million=2000000, cached_input_micros_per_million=40000,
            output_micros_per_million=8000000))
        raw = {**formal._public_config_values(config, config.price_table), "reviewed_on": "2026-11-02"}
        path = self.root / "v12-public.json"
        path.write_text(json.dumps(raw), encoding="utf8")
        return config, raw, path

    def _v12_register(self, batch_id):
        config, raw, path = self._v12_public_config()
        registered = formal.register_real_batch(
            preparation_dir=self.preparation, out_root=self.root / "batches",
            request_model=config.model_id, public_request_config=path,
            generation_params={"temperature": 0, "max_tokens": 1024},
            isolated_test=True, provider_kind=formal.RealAdapterProvider.kind, batch_id=batch_id)
        return config, raw, Path(registered["batch_dir"])

    def test_v12_register_freezes_public_values_without_key_or_provider(self):
        with patch("aiadapter.config.load_config", side_effect=AssertionError("must not load secret config")), patch.object(
            formal, "real_provider_from_config", side_effect=AssertionError("no provider")), patch(
            "planning.ai_budget.reserve", side_effect=AssertionError("no reserve")):
            config, raw, batch = self._v12_register("v12-register")
            inspected = formal.inspect_formal_batch(batch)
        step1 = formal.read_step1(batch)
        self.assertEqual(step1["request_policy"]["public_request_config"], raw)
        self.assertEqual(inspected["request_policy"]["public_request_config"], raw)
        self.assertEqual(step1["request_policy"]["fixed_client_policy"], formal.FIXED_CLIENT_POLICY)
        self.assertNotIn("api_key", json.dumps(step1))
        self.assertNotIn("has_key", json.dumps(step1["request_policy"]))
        self.assertEqual(AiLedger.objects.count(), 0)

    def test_v12_rejects_secret_extra_fields_and_invalid_public_values(self):
        _, raw, path = self._v12_public_config()
        mutations = [
            lambda row: row.update(api_key="do-not-persist-test-secret"),
            lambda row: row.update(has_key=True),
            lambda row: row["price_table"].update(api_key="do-not-persist-test-secret"),
            lambda row: row.update(base_url="https://user:password@api.deepseek.com"),
            lambda row: row.update(max_response_bytes=0),
            lambda row: row["price_table"].update(input_micros_per_million=-1),
        ]
        for mutate in mutations:
            candidate = json.loads(json.dumps(raw))
            mutate(candidate)
            path.write_text(json.dumps(candidate), encoding="utf8")
            with self.assertRaises(formal.FormalDependencyError) as error:
                formal._read_public_request_config(path)
            self.assertNotIn("do-not-persist-test-secret", str(error.exception))
        with self.assertRaisesRegex(formal.FormalDependencyError, "必须提供公开请求配置"):
            formal.register_real_batch(preparation_dir=self.preparation, out_root=self.root,
                                       request_model="deepseek-flash")

    def test_v12_price_and_limits_drift_refuse_before_reserve_and_transport(self):
        from dataclasses import replace
        from aiadapter.transport import MockTransport
        config, _, batch = self._v12_register("v12-drift")
        cases = []
        for key, value in (("base_url", "https://api.deepseek.com/v1"), ("connect_timeout", 6),
                           ("total_timeout", 31), ("max_response_bytes", 262145),
                           ("max_output_tokens", 1025), ("max_input_bytes", 24001)):
            cases.append((replace(config, **{key: value}), None))
        for key, value in (("version", "changed"), ("source_date", "2026-11-02"),
                           ("input_micros_per_million", 2000001),
                           ("cached_input_micros_per_million", 40001),
                           ("output_micros_per_million", 8000001)):
            cases.append((config, replace(config.price_table, **{key: value})))
        for index, (current, price) in enumerate(cases):
            with self.subTest(index=index):
                transport = MockTransport([])
                provider = formal.RealAdapterProvider(config=current, price=price, transport=transport)
                with patch("planning.ai_budget.reserve", side_effect=AssertionError("no reserve")):
                    with self.assertRaisesRegex(formal.FormalDependencyError, "价表/请求设置与请求前冻结不同"):
                        formal.run_registered_batch(batch, provider_factory=lambda: provider,
                                                    limit=0, allow_isolated_test=True)
                self.assertEqual(provider.calls, 0)
                self.assertEqual(transport.calls, [])
        self.assertEqual(AiLedger.objects.count(), 0)

    def test_v12_matching_config_calls_mock_and_saved_candidates_need_no_provider(self):
        from dataclasses import replace
        from aiadapter.transport import MockTransport, MockResponse
        from experiments.tests_formal_real import ok_body
        config, _, batch = self._v12_register("v12-matching")
        step1 = formal.read_step1(batch)
        responses = []
        for task_id, binding in formal.bindings_from_freeze(step1).items():
            order = list(binding.search_input.searchable_must_visit_ids)
            if not order and binding.search_input.searchable_ids:
                order = [binding.search_input.searchable_ids[0]]
            count = 3 if task_id.startswith(("T09", "T10")) else 1
            responses.extend([MockResponse(body=ok_body(order=order, model=config.model_id))] * count)
        transport = MockTransport(responses)
        # Key不参与冻结，假传输可在无Key配置下工作。
        provider = formal.RealAdapterProvider(config=replace(config, api_key=""), transport=transport)
        formal.run_registered_batch(batch, provider_factory=lambda: provider, limit=0, allow_isolated_test=True)
        self.assertEqual(len(transport.calls), 14)
        self.assertEqual(AiLedger.objects.count(), 14)
        for call in transport.calls:
            self.assertEqual(call["payload"]["max_tokens"], 1024)
            self.assertEqual(call["payload"]["temperature"], 0)
            self.assertEqual(call["payload"]["thinking"], {"type": "disabled"})
            self.assertFalse(call["payload"]["stream"])
        before = (batch / formal.FREEZE_STEP2_NAME).read_bytes()
        formal.run_registered_batch(batch, provider_factory=lambda: self.fail("saved candidates need no Key/provider"),
                                    limit=0, allow_isolated_test=True)
        self.assertEqual((batch / formal.FREEZE_STEP2_NAME).read_bytes(), before)
        self.assertEqual(AiLedger.objects.count(), 14)

    def test_v12_cli_passes_explicit_public_json_to_register(self):
        _, _, path = self._v12_public_config()
        with patch.object(formal, "register_real_batch", return_value={"model_requests": 0}) as register, patch("sys.stdout", io.StringIO()):
            code = experiments_main(["formal", "register", "--preparation-dir", str(self.preparation),
                "--model", "deepseek-flash", "--public-request-config", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(register.call_args.kwargs["public_request_config"], path)
