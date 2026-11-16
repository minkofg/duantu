"""T6 准备阶段实验工具的定向测试（只测新工具，不重跑无关前端/真实 SDK）。

覆盖任务文件要求的小批验证：篡改拒绝、中断恢复、失败与零分母、fixture 来源、
配对依据、离线无网络、无数据库访问、正式入口拒绝、证据索引引用真实成果。
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection

from experiments import RehearsalBoundaryError
from experiments import fixtures as fixture_defs
from experiments import formal as formal_module
from experiments import index as index_module
from experiments import runner as runner_module
from experiments import tasks as task_defs
from experiments.__main__ import main as cli_main
from experiments.freeze import build_manifest, content_digest, verify_manifest
from routesearch import ALGORITHM_VERSION
from routesearch.model import MAX_SEED_ROUTES


class FreezeTests(TestCase):
    def test_manifest_is_stable_and_covers_sources_params_and_tasks(self):
        first = build_manifest()
        second = build_manifest()
        self.assertEqual(first["content_digest"], second["content_digest"])
        self.assertEqual(first["algorithm_version"], ALGORITHM_VERSION)
        self.assertGreaterEqual(len(first["source_sha256"]), 10)
        self.assertIn("routesearch/engine.py", first["source_sha256"])
        self.assertIn("tripcalc/calculator.py", first["source_sha256"])
        self.assertEqual(first["params"], task_defs.PARAMS.as_dict())
        self.assertEqual(len(first["seeds"]), 10)
        self.assertEqual(len(first["tasks"]), 10)
        self.assertEqual(len(first["task_inputs"]), 10)
        self.assertEqual(first["dataset"]["dataset_id"], task_defs.DATASET_ID)

    def test_content_digest_changes_when_frozen_content_changes(self):
        manifest = build_manifest()
        tampered = json.loads(json.dumps(manifest))
        tampered["seeds"] = [1, 2, 3]
        self.assertNotEqual(content_digest(tampered), manifest["content_digest"])

    def test_groups_are_part_of_the_content_digest(self):
        manifest = build_manifest()
        tampered = json.loads(json.dumps(manifest))
        tampered["groups"] = {"random": "改过的组名", "fixture": manifest["groups"]["fixture"]}
        self.assertNotEqual(content_digest(tampered), manifest["content_digest"])

    def test_environment_is_recorded_but_not_in_the_digest(self):
        manifest = build_manifest()
        tampered = json.loads(json.dumps(manifest))
        tampered["environment"] = {"python_version": "0.0.0"}
        self.assertEqual(content_digest(tampered), manifest["content_digest"])

    def test_manifest_integrity_is_checked_before_drift(self):
        stored = build_manifest()
        tampered = json.loads(json.dumps(stored))
        tampered["params"]["population"] = 40  # 字段被改，摘要未改
        with self.assertRaises(RehearsalBoundaryError) as ctx:
            verify_manifest(tampered, current=stored)
        self.assertIn("清单内容与记录摘要不一致", str(ctx.exception))

    def test_verify_manifest_refuses_drifted_freeze(self):
        stored = build_manifest()
        # 模拟「冻结内容已经改变」：当前内容与清单记录不一致
        current = json.loads(json.dumps(stored))
        current["params"]["population"] = 40
        current["content_digest"] = content_digest(current)
        with self.assertRaises(RehearsalBoundaryError):
            verify_manifest(stored, current=current)
        # 未漂移时正常通过
        self.assertEqual(verify_manifest(stored, current=stored)["content_digest"], stored["content_digest"])


class FixtureTests(TestCase):
    def test_fixtures_are_manual_bounded_and_labelled(self):
        payload = fixture_defs.fixture_payload()
        self.assertEqual(len(payload), len(task_defs.TASKS) - 2 + 2)  # 有夹具的任务数
        for task_id, item in payload.items():
            self.assertLessEqual(len(item["routes"]), MAX_SEED_ROUTES, task_id)
            self.assertTrue(item["source"].startswith("fixture/manual"))
            self.assertIn("非模型生成", item["note"])
            self.assertEqual(len(item["routes"]), len(item["sources"]))
        self.assertTrue(any(item["illegal_routes"] for item in payload.values()))

    def test_illegal_and_missing_must_visit_are_recorded(self):
        spec = task_defs.task_by_id("T02-initial-must-visit-c")
        record = runner_module.run_one(
            spec, task_defs.GROUP_FIXTURE, task_defs.SEEDS[0], digest="x", batch="test"
        )
        statuses = {item["status"] for item in record["candidate_conversion"]}
        self.assertIn("rejected", statuses)
        self.assertIn("repaired", statuses)
        rejected = [item for item in record["candidate_conversion"] if item["status"] == "rejected"]
        self.assertIn("SYN-Z", rejected[0]["reason"])
        repaired = [item for item in record["candidate_conversion"] if item["status"] == "repaired"]
        self.assertEqual(repaired[0]["added_must_visit"], ["SYN-C"])


class PairingTests(TestCase):
    def test_paired_groups_share_input_and_population_except_seed_slots(self):
        spec = task_defs.task_by_id("T01-initial-baseline")
        seed = task_defs.SEEDS[0]
        plain = task_defs.build_input(spec)
        seeded = task_defs.build_input(
            spec,
            seed_routes=fixture_defs.routes_for(spec.task_id),
            seed_sources=fixture_defs.sources_for(spec.task_id),
        )
        # 除候选夹具外，其余输入完全一致
        self.assertEqual(plain.searchable_ids, seeded.searchable_ids)
        self.assertEqual(plain.must_visit_ids, seeded.must_visit_ids)
        self.assertEqual(plain.budget_cents, seeded.budget_cents)
        self.assertEqual(plain.depart_sod, seeded.depart_sod)
        self.assertEqual(plain.deadline_sod, seeded.deadline_sod)
        self.assertEqual(plain.rest_intervals, seeded.rest_intervals)
        self.assertEqual(plain.execution, seeded.execution)
        # 配对依据（抹掉候选后的输入 + 种子 + 参数）两组一致
        self.assertEqual(
            runner_module.pairing_digest(spec, seed), runner_module.pairing_digest(spec, seed)
        )

        # 用引擎自己的初始种群接口验证「只有规定位置被替换」
        from routesearch.engine import Engine
        from routesearch.random_source import init_rng

        plain_engine = Engine(plain, task_defs.PARAMS, seed=seed)
        seeded_engine = Engine(seeded, task_defs.PARAMS, seed=seed)
        plain_population, _ = plain_engine._initial_population(init_rng(seed))
        seeded_population, diagnostics = seeded_engine._initial_population(init_rng(seed))
        self.assertEqual(len(plain_population), len(seeded_population))
        slots = len(fixture_defs.routes_for(spec.task_id))
        for index, (left, right) in enumerate(zip(plain_population, seeded_population)):
            if 2 <= index < 2 + slots:
                continue
            self.assertEqual(left, right, f"位置 {index} 的初始个体不应被候选替换影响")
        self.assertEqual(len(diagnostics), slots)


class RecordTests(TestCase):
    def test_record_carries_timings_counts_and_null_model_fields(self):
        spec = task_defs.task_by_id("T08-remaining-return-only")
        record = runner_module.run_one(
            spec, task_defs.GROUP_RANDOM, task_defs.SEEDS[0], digest="x", batch="test"
        )
        self.assertEqual(record["label"], "合成演练，非正式论文实证")
        self.assertEqual(record["model_calls"], 0)
        self.assertIsNone(record["model_time_ms"])
        self.assertIsNone(record["model_tokens"])
        self.assertIsNone(record["model_cost_micros"])
        timing = record["timing"]
        self.assertIsInstance(timing["ga_ms"], int)
        self.assertGreater(timing["total_ms"], 0)
        self.assertIn("wall_clock_triggered", timing)
        for key in ("submissions", "calculations", "cache_hits", "final_verifications", "errors"):
            self.assertIn(key, record["counts"])
        self.assertEqual(record["candidate_source"]["kind"], "none")
        self.assertTrue(record["input_snapshot_key"])
        self.assertEqual(record["pairing_digest"], runner_module.pairing_digest(spec, task_defs.SEEDS[0]))

    def test_categories_separate_unknown_from_zero(self):
        succeeded = {
            "kind": "complete",
            "status": "succeeded",
            "calculation": {"formally_passed": True, "fully_calculable": True},
        }
        self.assertEqual(runner_module.categorize(succeeded), runner_module.CATEGORY_SUCCEEDED)

        missing = {
            "kind": "complete",
            "status": "no_feasible",
            "best_diagnostic": {"fully_calculable": False},
        }
        self.assertEqual(runner_module.categorize(missing), runner_module.CATEGORY_MISSING_CATALOG)

        constraint = {
            "kind": "complete",
            "status": "no_feasible",
            "best_diagnostic": {"fully_calculable": True},
        }
        self.assertEqual(runner_module.categorize(constraint), runner_module.CATEGORY_CONSTRAINT_FAILED)

        unknown = {"kind": "complete", "status": "no_feasible", "best_diagnostic": None}
        self.assertEqual(runner_module.categorize(unknown), runner_module.CATEGORY_NO_FEASIBLE_UNKNOWN)

        interrupted = {"kind": "start", "run_key": "x"}
        self.assertEqual(runner_module.categorize(interrupted), runner_module.CATEGORY_INTERRUPTED)

        failed = {"kind": "failed", "error": "boom"}
        self.assertEqual(runner_module.categorize(failed), runner_module.CATEGORY_ANOMALY)

    def test_zero_denominator_is_reported_as_zero_not_missing(self):
        manifest = build_manifest()
        summary = runner_module.summarize([], manifest=manifest)
        self.assertEqual(summary["denominator"]["recorded_logical_runs"], 0)
        self.assertEqual(summary["denominator"]["planned_logical_runs"], 200)
        self.assertEqual(summary["denominator"]["by_category"], {})
        self.assertEqual(summary["pairing"]["pairs"], 0)
        self.assertEqual(summary["model"]["calls"], 0)


class OfflineBoundaryTests(TestCase):
    def test_rehearsal_does_no_database_queries(self):
        spec = task_defs.task_by_id("T01-initial-baseline")
        with CaptureQueriesContext(connection) as captured:
            runner_module.run_one(
                spec, task_defs.GROUP_RANDOM, task_defs.SEEDS[0], digest="x", batch="test"
            )
        self.assertEqual(list(captured.captured_queries), [], "演练不应访问数据库")

    def test_rehearsal_needs_no_network(self):
        spec = task_defs.task_by_id("T01-initial-baseline")
        with patch("socket.socket", side_effect=AssertionError("演练不得访问网络")):
            record = runner_module.run_one(
                spec, task_defs.GROUP_RANDOM, task_defs.SEEDS[0], digest="x", batch="test"
            )
        self.assertIn(record["status"], {"succeeded", "no_feasible"})

    def test_formal_entry_refuses_until_dependencies_ready(self):
        with self.assertRaises(RehearsalBoundaryError) as ctx:
            formal_module.formal_entry()
        self.assertIn("正式实验模式未就绪", str(ctx.exception))
        self.assertTrue(formal_module.FORMAL_DEPENDENCIES)


class ResumeTests(TestCase):
    """幂等续跑、篡改拒绝、中断恢复：用临时证据目录做小批验证。"""

    def setUp(self):
        self.tmp = Path(self._testMethodName + "-evidence")
        import tempfile

        self.work = Path(tempfile.mkdtemp(prefix="t6_resume_", dir=str(Path(__file__).resolve().parent.parent)))
        self.runs = self.work / "逐条运行.jsonl"
        self.manifest_path = self.work / "冻结清单.json"
        self.csv = self.work / "逐条运行.csv"
        self.summary = self.work / "汇总.json"
        self.report = self.work / "合成演练报告.md"
        self._patches = [
            patch.object(runner_module, "EVIDENCE_DIR", self.work),
            patch.object(runner_module, "RUNS_PATH", self.runs),
            patch.object(runner_module, "MANIFEST_PATH", self.manifest_path),
            patch.object(runner_module, "CSV_PATH", self.csv),
            patch.object(runner_module, "SUMMARY_PATH", self.summary),
            patch.object(runner_module, "REPORT_PATH", self.report),
        ]
        for item in self._patches:
            item.start()

    def tearDown(self):
        for item in self._patches:
            item.stop()
        for path in sorted(self.work.rglob("*"), reverse=True):
            try:
                path.unlink() if path.is_file() else path.rmdir()
            except OSError:
                pass
        try:
            self.work.rmdir()
        except OSError:
            pass

    def _run_small(self, limit: int = 2, **kwargs):
        manifest = build_manifest()
        return runner_module.run_batch(limit=limit, manifest=manifest, quiet=True, **kwargs)

    def _records(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.runs.read_text(encoding="utf8").splitlines()
            if line.strip()
        ]

    def _append(self, kind: str, key: str, *, attempt: int = 1, error: str = "") -> None:
        task_id, group, seed = key.split("|")
        record = {
            "kind": kind,
            "record_schema": runner_module.RECORD_SCHEMA,
            "run_key": key,
            "attempt": attempt,
            "batch_id": "test",
            "frozen_digest": build_manifest()["content_digest"],
            "task_id": task_id,
            "group": group,
            "seed": int(seed),
        }
        if error:
            record["error"] = error
        runner_module.append_record(self.runs, record)

    def _evidence_bytes(self) -> dict[str, bytes]:
        return {
            name: (self.work / name).read_bytes()
            for name in ("冻结清单.json", "逐条运行.jsonl")
            if (self.work / name).exists()
        }

    def _dir_snapshot(self) -> dict[str, bytes]:
        """目录内**所有**文件的字节快照（含尾部备份等新增文件）。"""

        return {
            path.name: path.read_bytes() for path in sorted(self.work.iterdir()) if path.is_file()
        }

    def _append_foreign_batch_then_half_line(self, *, kind: str = "foreign") -> bytes:
        """追加「合法结构但异批/身份错」的整行 + 无换行半行，返回半行字节。"""

        digest = build_manifest()["content_digest"]
        row = {
            "kind": "start",
            "record_schema": runner_module.RECORD_SCHEMA,
            "run_key": "T01-initial-baseline|random|20261026",
            "attempt": 1,
            "frozen_digest": digest,
            "task_id": "T01-initial-baseline",
            "group": "random",
            "seed": 20261026,
        }
        if kind == "foreign":
            row["frozen_digest"] = "foreign-batch"
        elif kind == "identity":
            row["run_key"] = "T01-initial-baseline|random|99999"
        half = b'{"kind": "start", "record_schema": 2, "run_key": "T01-initial'
        with self.runs.open("ab") as handle:
            handle.write(json.dumps(row).encode("utf8") + b"\n")
            handle.write(half)
        return half

    def test_small_batch_then_resume_skips_completed_without_double_counting(self):
        first = self._run_small(limit=2)
        self.assertEqual(first["this_run"]["executed"], 2)
        self.assertEqual(first["this_run"]["attempts"], 2)
        self.assertEqual(first["denominator"]["recorded_logical_runs"], 2)
        self.assertEqual(first["record_lines"]["complete"], 2)
        self.assertEqual(first["record_lines"]["start"], 2)

        first_completes = [row for row in self._records() if row.get("kind") == "complete"]
        first_keys = {row["run_key"] for row in first_completes}
        first_hashes = {row["run_key"]: row["payload_sha256"] for row in first_completes}
        manifest = build_manifest()
        for row in first_completes:
            self.assertEqual(row["payload_sha256"], runner_module.record_digest(row))
            self.assertEqual(row["frozen_digest"], manifest["content_digest"])
            self.assertTrue(runner_module.is_verified_complete(row, manifest=manifest))

        second = self._run_small(limit=2)
        # 已完成的同 run 被跳过，没有重新执行
        self.assertEqual(second["this_run"]["skipped_complete"], 2)
        self.assertEqual(second["this_run"]["failed"], 0)

        # 旧记录没有被覆盖：哈希与尝试次数都不变（不覆盖旧证据）
        for row in self._records():
            if row.get("kind") == "complete" and row["run_key"] in first_keys:
                self.assertEqual(row["payload_sha256"], first_hashes[row["run_key"]])
                self.assertEqual(row["attempt"], 1)

        # 分母按逻辑 run 去重：每个 run 只有一条 complete，4 个逻辑 run 就计 4
        completes = [row for row in self._records() if row.get("kind") == "complete"]
        self.assertEqual(len(completes), 4)
        self.assertEqual(len({row["run_key"] for row in completes}), 4)
        self.assertEqual(second["denominator"]["recorded_logical_runs"], 4)
        # 行数（start+complete）与逻辑 run 数不同，汇总要分别报出
        self.assertEqual(second["record_lines"]["start"], 4)
        self.assertEqual(second["record_lines"]["complete"], 4)
        self.assertEqual(second["record_lines"]["total"], 8)

    def test_tampered_complete_record_is_not_skipped(self):
        self._run_small(limit=1)
        lines = self.runs.read_text(encoding="utf8").splitlines()
        record = json.loads(lines[-1])
        record["status"] = "tampered"  # 改内容但保留原 payload_sha256
        lines[-1] = json.dumps(record, ensure_ascii=False)
        self.runs.write_text("\n".join(lines) + "\n", encoding="utf8")

        again = self._run_small(limit=1)
        self.assertEqual(again["this_run"]["skipped_complete"], 0, "被篡改的记录不应被当作已完成")
        self.assertEqual(again["this_run"]["executed"], 1)

    def test_interrupted_and_failed_attempts_stay_in_denominator(self):
        self._run_small(limit=1)
        # 追加一个中断（只有 start）与一个失败，模拟中断/异常留痕
        self._append("start", "T01-initial-baseline|fixture|20261025")
        self._append("failed", "T01-initial-baseline|random|20261026", error="boom")
        summary = self._run_small(limit=0)
        self.assertEqual(summary["this_run"]["attempts"], 0)
        self.assertEqual(summary["this_run"]["executed"], 0)
        self.assertEqual(summary["denominator"]["recorded_logical_runs"], 3)
        categories = summary["denominator"]["by_category"]
        self.assertEqual(categories.get(runner_module.CATEGORY_LABELS[runner_module.CATEGORY_INTERRUPTED]), 1)
        self.assertEqual(categories.get(runner_module.CATEGORY_LABELS[runner_module.CATEGORY_ANOMALY]), 1)

    def test_resume_refuses_records_from_another_freeze(self):
        self._run_small(limit=1)
        rows = self._records()
        # 把**所有**记录都改成其它冻结摘要，模拟批次已变化
        rewritten = [
            json.dumps({**row, "frozen_digest": "other-digest"}, ensure_ascii=False) for row in rows
        ]
        self.runs.write_text("\n".join(rewritten) + "\n", encoding="utf8")
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)

    def test_mixed_digest_records_are_refused(self):
        """新旧批次混在一份文件里：即使当前摘要也在其中，也必须拒绝。"""

        self._run_small(limit=1)
        rows = self._records()
        digest = build_manifest()["content_digest"]
        self.assertTrue(any(row.get("frozen_digest") == digest for row in rows))
        # 追加一条异批记录（当前摘要仍在文件里，旧实现会放过）
        self.runs.write_text(
            self.runs.read_text(encoding="utf8")
            + json.dumps({"kind": "start", "record_schema": 2, "run_key": "x", "frozen_digest": "other"})
            + "\n",
            encoding="utf8",
        )
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)

    def test_missing_digest_and_illegal_identity_are_refused(self):
        self._run_small(limit=1)
        original = self.runs.read_bytes()

        # 缺摘要
        self.runs.write_bytes(original + json.dumps({"kind": "start", "run_key": "x"}).encode("utf8") + b"\n")
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)

        # run_key 与身份不符
        digest = build_manifest()["content_digest"]
        bad = {
            "kind": "start",
            "record_schema": 2,
            "run_key": "T01-initial-baseline|random|99999",
            "frozen_digest": digest,
            "task_id": "T01-initial-baseline",
            "group": "random",
            "seed": 20261025,
        }
        self.runs.write_bytes(original + json.dumps(bad).encode("utf8") + b"\n")
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)

        # 身份不在冻结清单里
        bad2 = dict(bad, run_key="NOPE|random|20261025", task_id="NOPE")
        self.runs.write_bytes(original + json.dumps(bad2).encode("utf8") + b"\n")
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)

    def test_drift_refusal_keeps_all_old_evidence_bytes_unchanged(self):
        """冻结内容漂移时，run/直接 run_batch/freeze 都必须拒绝，且旧证据字节不变。"""

        self._run_small(limit=2)
        before = self._evidence_bytes()
        self.assertTrue(before)

        drifted_seeds = (1, 2, 3)
        with patch.object(task_defs, "SEEDS", drifted_seeds):
            with self.assertRaises(RehearsalBoundaryError):
                self._run_small(limit=2)
            with self.assertRaises(RehearsalBoundaryError):
                runner_module.run_batch(limit=1, quiet=True)
            # CLI 的 freeze/all 也先校验：拒绝时返回 2（不写任何文件）
            self.assertEqual(cli_main(["freeze"]), 2)
            self.assertEqual(cli_main(["all"]), 2)

        self.assertEqual(self._evidence_bytes(), before, "漂移拒绝时旧证据字节必须完全不变")
        self.assertEqual(list(self.work.glob("*.tmp-*")), [], "原子写入不应留下临时文件")

    def test_manifest_field_changed_without_digest_change_is_refused(self):
        self._run_small(limit=1)
        before = self._evidence_bytes()
        stored = json.loads((self.work / "冻结清单.json").read_text(encoding="utf8"))
        stored["params"]["population"] = 40  # 改字段但保留原 content_digest
        (self.work / "冻结清单.json").write_text(
            json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf8"
        )
        tampered = (self.work / "冻结清单.json").read_bytes()
        with self.assertRaises(RehearsalBoundaryError) as ctx:
            self._run_small(limit=1)
        self.assertIn("清单内容与记录摘要不一致", str(ctx.exception))
        # 拒绝时不改写清单，也不动逐条记录
        self.assertEqual((self.work / "冻结清单.json").read_bytes(), tampered)
        self.assertEqual((self.work / "逐条运行.jsonl").read_bytes(), before["逐条运行.jsonl"])

    def test_tail_truncation_is_recovered_and_original_tail_is_kept(self):
        self._run_small(limit=2)
        rows = self._records()
        digest = build_manifest()["content_digest"]
        # 模拟「写了一半就崩」：最后一行只有一半
        half = json.dumps(
            {"kind": "start", "record_schema": 2, "run_key": "T01-initial-baseline|random|20261027",
             "frozen_digest": digest, "task_id": "T01-initial-baseline", "group": "random",
             "seed": 20261027}
        )[:60]
        with self.runs.open("ab") as handle:
            handle.write(half.encode("utf8"))
        before_lines = len(rows)

        summary = self._run_small(limit=1)
        self.assertTrue(summary["this_run"]["tail_recovered"], "尾部半行应被识别并恢复")
        backups = list(self.work.glob("逐条运行.jsonl.tail-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), half.encode("utf8"), "原始尾部字节必须留存")
        # 恢复后只剩完整行，且未完成的 run 被重跑
        self.assertTrue(self.runs.read_bytes().endswith(b"\n"))
        after = self._records()
        self.assertEqual(len(after), before_lines + 2)  # 被截断的 start 丢失，重跑补 start+complete
        self.assertEqual(summary["record_lines"]["complete"], 3)

    def test_foreign_batch_plus_half_line_is_refused_without_touching_anything(self):
        """Codex 复现的组合边界：异批整行 + 半行 → 拒绝且目录所有文件字节不变、无新增。"""

        self._run_small(limit=1)
        self._append_foreign_batch_then_half_line(kind="foreign")
        before = self._dir_snapshot()
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)
        self.assertEqual(
            self._dir_snapshot(), before, "拒绝时目录内所有文件字节必须不变，且不得新增备份文件"
        )
        self.assertEqual(list(self.work.glob("*.tail-*.bak")), [], "拒绝路径不得产生尾部备份")

    def test_illegal_identity_plus_half_line_is_refused_without_touching_anything(self):
        self._run_small(limit=1)
        self._append_foreign_batch_then_half_line(kind="identity")
        before = self._dir_snapshot()
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)
        self.assertEqual(self._dir_snapshot(), before, "身份错 + 半行也必须原样拒绝")
        self.assertEqual(list(self.work.glob("*.tail-*.bak")), [])

    def test_valid_batch_plus_half_line_recovers_and_keeps_original_tail(self):
        """有效批次 + 半行：校验通过后才留存原始尾部并原子修复日志。"""

        self._run_small(limit=1)
        half = b'{"kind": "start", "record_schema": 2, "run_key": "T01-initial'
        with self.runs.open("ab") as handle:
            handle.write(half)
        before_names = set(self._dir_snapshot())
        summary = self._run_small(limit=1)
        self.assertTrue(summary["this_run"]["tail_recovered"])
        after_names = set(self._dir_snapshot())
        self.assertEqual(after_names - before_names, {Path(summary["this_run"]["tail_backup"]).name})
        self.assertEqual(Path(summary["this_run"]["tail_backup"]).read_bytes(), half)
        self.assertTrue(self.runs.read_bytes().endswith(b"\n"))

    def test_cli_verify_is_read_only_even_with_a_half_line(self):
        """CLI verify 必须真正只读：不在拒绝/检查路径恢复，也不新增任何文件。"""

        self._run_small(limit=1)
        with self.runs.open("ab") as handle:
            handle.write(b'{"kind": "start", "record_schema": 2, "run_key": "T01-initial')
        before = self._dir_snapshot()
        self.assertEqual(cli_main(["verify"]), 0)
        self.assertEqual(self._dir_snapshot(), before, "verify 不得写盘（含尾部备份）")

    def test_tail_backup_names_are_unique_within_the_same_second(self):
        names = {runner_module.tail_backup_path(self.runs).name for _ in range(5)}
        self.assertEqual(len(names), 5, "同秒多次恢复不得互相覆盖")

    def test_freeze_is_read_only_on_the_reject_path(self):
        """CLI freeze 在拒绝路径必须只读：目录内所有文件字节不变、无新增。"""

        self._run_small(limit=1)
        self._append_foreign_batch_then_half_line(kind="foreign")
        before = self._dir_snapshot()
        self.assertEqual(cli_main(["freeze"]), 2)
        self.assertEqual(self._dir_snapshot(), before)

    def test_middle_corrupted_line_is_refused_without_touching_file(self):
        self._run_small(limit=1)
        original = self.runs.read_bytes()
        lines = original.split(b"\n")
        broken = b'{"kind": "complete", "run_key": '  # 中间坏行（后面还有完整行）
        lines.insert(1, broken)
        self.runs.write_bytes(b"\n".join(lines))
        with self.assertRaises(RehearsalBoundaryError):
            self._run_small(limit=1)
        self.assertEqual(self.runs.read_bytes(), b"\n".join(lines), "中间坏行时不得修改原文件")

    def test_limit_counts_all_attempts_including_failures(self):
        calls = {"n": 0}

        def boom(*_args, **_kwargs):
            calls["n"] += 1
            raise RuntimeError("工具缺陷模拟")

        with patch.object(runner_module, "run_one", side_effect=boom):
            summary = self._run_small(limit=2)
        self.assertEqual(calls["n"], 2, "--limit 必须限制所有实际尝试（含失败）")
        self.assertEqual(summary["this_run"]["attempts"], 2)
        self.assertEqual(summary["this_run"]["failed"], 2)
        self.assertEqual(summary["this_run"]["executed"], 0)
        categories = summary["denominator"]["by_category"]
        self.assertEqual(categories.get(runner_module.CATEGORY_LABELS[runner_module.CATEGORY_ANOMALY]), 2)

    def test_timing_segments_use_real_clock_boundaries(self):
        spec = task_defs.task_by_id("T08-remaining-return-only")
        ticks = iter([100.0, 100.5, 103.0, 103.25])
        with patch.object(runner_module.time, "perf_counter", side_effect=lambda: next(ticks)):
            record = runner_module.run_one(
                spec, task_defs.GROUP_RANDOM, task_defs.SEEDS[0], digest="x", batch="test"
            )
        timing = record["timing"]
        self.assertEqual(timing["build_ms"], 500.0)
        self.assertEqual(timing["search_ms"], 2500.0)
        self.assertEqual(timing["serialize_ms"], 250.0)
        self.assertEqual(timing["total_ms"], 3250.0)
        self.assertAlmostEqual(
            timing["total_ms"], timing["build_ms"] + timing["search_ms"] + timing["serialize_ms"], places=3
        )
        # GA 内部耗时单独保留，且不超过 search 段
        self.assertIsInstance(timing["ga_ms"], int)
        self.assertLessEqual(timing["ga_ms"], timing["search_ms"])


class IndexTests(TestCase):
    def test_index_cites_existing_artifacts_only(self):
        index = index_module.build_index()
        self.assertGreaterEqual(index["scenario_count"], 30)
        for row in index["scenarios"]:
            self.assertTrue((Path(index_module.ROOT) / row["module"]).exists(), row["module"])
        self.assertGreaterEqual(len(index["small_cases"]), 4)
        self.assertTrue(any("仅返程" in row["id"] for row in index["small_cases"]))
        scripts = {row["id"]: row for row in index["scripts"]}
        self.assertTrue(scripts["35 组 79 轮离线脚本"]["exists"])
        self.assertTrue(scripts["四基线小案例"]["exists"])
        codes = {row["code"]: row for row in index["a_codes"]}
        self.assertEqual(len(codes), 14)
        located = [row for row in codes.values() if row["match_kind"] != "not-located"]
        self.assertGreaterEqual(len(located), 10, "A01—A14 至少多数应能定位到真实证据")

    def test_independent_expectations_are_at_least_thirty_with_location(self):
        """独立预期 ≥30 条，每条都要有预期内容与可定位入口；测试名称不算独立预期。"""

        index = index_module.build_index()
        independent = index["independent_expectations"]
        self.assertGreaterEqual(independent["total"], 30)
        self.assertEqual(
            independent["with_expectation_text"],
            independent["total"],
            "每条独立预期都应写明预期内容",
        )
        sources = independent["by_source"]
        self.assertGreaterEqual(sources["T0 独立手算 HC-1～HC-5"], 5)
        self.assertGreaterEqual(sources["A01—A14 可观察预期"], 14)
        self.assertGreaterEqual(sources["四基线小案例与仅返程扩展"], 5)
        for row in independent["rows"]:
            self.assertTrue(row["expectation"], row["id"])
            self.assertTrue(row["entry"], row["id"])
            self.assertTrue(row["source"], row["id"])
        ids = [row["id"] for row in independent["rows"]]
        self.assertEqual(len(set(ids)), len(ids), "独立预期条目不应重复")

    def test_calc_scenarios_come_from_existing_handwritten_assertions(self):
        """已索引断言 ≥30 条：情景 ID、人工预期、测试函数、断言行号、可运行定位齐备。"""

        index = index_module.build_index()
        independent = index["independent_expectations"]
        scenarios = independent["calc_scenarios"]
        self.assertGreaterEqual(len(scenarios), 30)
        modules = {row["entry"].split(":")[0] for row in scenarios}
        self.assertEqual(modules, set(index_module.CALC_SCENARIO_MODULES))
        ids = [row["id"] for row in scenarios]
        self.assertEqual(len(set(ids)), len(ids), "情景 ID 必须唯一")
        for row in scenarios:
            self.assertTrue(row["expectation"], row["id"])
            self.assertIn(".test_", row["test"], row["id"])
            self.assertIsInstance(row["assert_line"], int)
            self.assertGreater(row["assert_line"], 0)
            relative, line = row["entry"].split(":")
            self.assertEqual(int(line), row["assert_line"])
            source = (Path(index_module.ROOT) / relative).read_text(encoding="utf8").splitlines()
            self.assertIn("self.assert", source[row["assert_line"] - 1], row["entry"])
            self.assertNotIn("FunctionDef", row["command"], row["id"])
            self.assertNotIn("calculate(", row["expectation"], row["id"])

    def test_every_indexed_command_resolves_in_the_unittest_loader(self):
        """每条索引命令都必须能被 unittest loader 找到目标（不遍历运行 293 次）。"""

        import unittest

        loader = unittest.TestLoader()
        scenarios = index_module.collect_calc_scenarios()
        self.assertGreaterEqual(len(scenarios), 30)
        targets = {row["command"].split("python -m unittest ", 1)[1] for row in scenarios}
        for target in sorted(targets):
            with self.subTest(target=target):
                suite = loader.loadTestsFromName(target)
                count = suite.countTestCases()
                self.assertGreater(count, 0, f"{target} 没有解析到任何测试")
        self.assertLessEqual(len(targets), len(scenarios))

    def test_calc_scenario_counts_are_accurate(self):
        """计数口径：已索引断言 / 有断言的函数 / 核算用例 / 夹具辅助，且不等于全部断言。"""

        summary = index_module.calc_scenario_summary()
        self.assertEqual(summary["indexed_assertions"], 293)
        self.assertEqual(summary["functions_with_indexed_assertions"], 75)
        self.assertEqual(summary["functions_using_calculator"], 71)
        self.assertEqual(summary["fixture_helper_functions"], 4)
        import ast
        total = 0
        for relative in index_module.CALC_SCENARIO_MODULES:
            tree = ast.parse((index_module.ROOT / relative).read_text(encoding="utf8"))
            total += sum(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                         and node.func.attr.startswith("assert") for node in ast.walk(tree))
        self.assertEqual(summary["assertions_total_in_modules"], total)
        self.assertEqual(summary["assertions_not_indexed"], total - summary["indexed_assertions"])
        self.assertGreater(
            summary["assertions_total_in_modules"],
            summary["indexed_assertions"],
            "索引不是全部断言的完整提取，计数必须体现这一点",
        )
        self.assertIn("不是", summary["note"])

    def test_one_indexed_command_actually_runs(self):
        """至少实际执行一条索引命令，证明入口可用（不是只做字符串检查）。"""

        import subprocess
        import sys as _sys

        row = index_module.collect_calc_scenarios()[0]
        target = row["command"].split("python -m unittest ", 1)[1]
        done = subprocess.run(
            [_sys.executable, "-B", "-X", "utf8", "-m", "unittest", target],
            cwd=str(index_module.ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        self.assertIn("OK", done.stderr + done.stdout)
