"""重放确定性（跨进程）与请求终态的原子提交。"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import close_old_connections
from django.test import Client, TransactionTestCase
from django.urls import reverse

from planning import request_log
from planning.models import AiBatch, GenerationRequest, SearchRun, Trip
from planning.testutils import import_catalog, make_users, ready_trip, seed_candidates

ROOT = Path(__file__).resolve().parents[1]

TRACE_SNIPPET = """
import json, random, sys
sys.path.insert(0, r"__ROOT__")
from routesearch.model import Individual
from routesearch.operators import blend_selection
codes = tuple("QA-%02d" % index for index in range(24))
first = Individual(permutation=codes, selected=frozenset(codes[::2]))
second = Individual(permutation=tuple(reversed(codes)), selected=frozenset(codes[1::2]))
rng = random.Random(197)
print(json.dumps([sorted(blend_selection(rng, first, second)) for _ in range(16)]))
"""


def blend_trace_in_subprocess(hash_seed: str) -> str:
    env = {
        **os.environ,
        "PYTHONHASHSEED": hash_seed,
        "PYTHONDONTWRITEBYTECODE": "1",
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_CONFIG_PATH": str(ROOT / "review-NO-REAL-KEY.json"),
        "AMAP_CONFIG_PATH": str(ROOT / "review-NO-REAL-AMAP.json"),
    }
    env.pop("DEEPSEEK_PRICE_JSON", None)
    snippet = TRACE_SNIPPET.replace("__ROOT__", str(ROOT))
    raw = subprocess.check_output(
        [sys.executable, "-B", "-X", "utf8", "-c", snippet], env=env, cwd=ROOT
    ).decode("utf-8").strip()
    return json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))


class SelectionDeterminismTests(TransactionTestCase):
    """选择位随机数必须绑定到候选ID的稳定顺序。"""

    def test_blend_selection_matches_sorted_reference(self):
        from routesearch.model import Individual
        from routesearch.operators import blend_selection

        codes = tuple(f"QA-{index:02}" for index in range(24))
        first = Individual(permutation=codes, selected=frozenset(codes[::2]))
        second = Individual(permutation=tuple(reversed(codes)), selected=frozenset(codes[1::2]))

        def reference(rng):
            selected = set()
            for code in sorted(set(first.permutation) | set(second.permutation)):
                source = first if rng.random() < 0.5 else second
                if code in source.selected:
                    selected.add(code)
            return frozenset(selected)

        actual_rng, expected_rng = random.Random(197), random.Random(197)
        for _ in range(16):
            self.assertEqual(
                sorted(blend_selection(actual_rng, first, second)),
                sorted(reference(expected_rng)),
            )

    def test_selection_trace_is_identical_across_hash_seeds(self):
        traces = {seed: blend_trace_in_subprocess(seed) for seed in ("1", "2", "7")}
        self.assertEqual(len(set(traces.values())), 1, traces)


class TerminalAtomicCommitTests(TransactionTestCase):
    """带 processing 条件的原子终态提交：读到旧 processing 的回调不能覆盖已提交终态。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)

    def test_stale_processing_read_cannot_overwrite_committed_terminal(self):
        trip = Trip.objects.create(owner=self.alice, name="原子终态用例", trip_date="2026-10-27")
        row = GenerationRequest.objects.create(
            owner=self.alice, trip=trip, request_key="atomic-finish", status="processing"
        )
        both_read = threading.Barrier(2)
        winner_done = threading.Event()
        errors: list[str] = []
        from django.db.models.query import QuerySet

        original_first = QuerySet.first

        def synchronised_first(query):
            result = original_first(query)
            if (
                query.model is GenerationRequest
                and result is not None
                and result.pk == row.pk
                and result.status == "processing"
            ):
                both_read.wait(timeout=8)
                if threading.current_thread().name == "loser":
                    if not winner_done.wait(8):
                        raise AssertionError("赢家没有先落终态")
            return result

        def worker(outcome: str, name: str):
            close_old_connections()
            try:
                current = GenerationRequest.objects.get(pk=row.pk)
                request_log.finish(
                    current, outcome=outcome, error_code="" if outcome == "passed" else "LATE_FAILURE"
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                if name == "winner":
                    winner_done.set()
                close_old_connections()

        with patch.object(QuerySet, "first", new=synchronised_first):
            threads = [
                threading.Thread(target=worker, args=("passed", "winner"), name="winner"),
                threading.Thread(target=worker, args=("input_error", "loser"), name="loser"),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(errors, [])
        row.refresh_from_db()
        self.assertEqual(row.status, "passed", "读到旧 processing 的回调覆盖了已提交终态")
        self.assertEqual(row.error_code, "")
        detail = dict(row.detail or {})
        self.assertTrue(detail.get("ignored_finishes"), "竞争失败没有留下审计")

    def test_owner_flag_false_never_finalises(self):
        trip = Trip.objects.create(owner=self.alice, name="非归属回调", trip_date="2026-10-27")
        row = GenerationRequest.objects.create(
            owner=self.alice, trip=trip, request_key="not-owner", status="processing"
        )
        request_log.finish(row, outcome="input_error", error_code="DUPLICATE", owned=False)
        row.refresh_from_db()
        self.assertEqual(row.status, "processing", "并发重复尝试把原生成提前定性了")
        self.assertTrue((row.detail or {}).get("concurrent_attempts"))
        # 归属者随后正常落终态
        request_log.finish(row, outcome="passed")
        row.refresh_from_db()
        self.assertEqual(row.status, "passed")


class AuditAppendConcurrencyTests(TransactionTestCase):
    """审计追加必须是原子的：不得用旧整份 detail 覆盖已提交的原结果。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)

    def _record(self, key: str = "audit-race") -> GenerationRequest:
        trip = Trip.objects.create(owner=self.alice, name="审计并发用例", trip_date="2026-10-27")
        return GenerationRequest.objects.create(
            owner=self.alice, trip=trip, request_key=key, status="processing"
        )

    def test_audit_append_cannot_clobber_committed_response(self):
        record = self._record()
        audit_read = threading.Event()
        primary_done = threading.Event()
        local = threading.local()
        errors: list[str] = []
        from django.db.models.query import QuerySet

        original_first = QuerySet.first

        def controlled_first(query):
            result = original_first(query)
            if (
                query.model is GenerationRequest
                and result is not None
                and result.pk == record.pk
                and threading.current_thread().name == "qa-audit"
            ):
                local.reads = getattr(local, "reads", 0) + 1
                if local.reads == 2:
                    audit_read.set()
                    if not primary_done.wait(8):
                        raise AssertionError("归属者没有先提交")
            return result

        def audit_worker():
            close_old_connections()
            try:
                request_log.finish(
                    GenerationRequest.objects.get(pk=record.pk), outcome="input_error", owned=False
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                close_old_connections()

        with patch.object(QuerySet, "first", new=controlled_first):
            thread = threading.Thread(target=audit_worker, name="qa-audit")
            thread.start()
            try:
                self.assertTrue(audit_read.wait(8), "没有进入预期的审计读写交错")
                request_log.finish(
                    record,
                    outcome="passed",
                    response={"ok": True, "status": "succeeded", "run_id": 42, "preview_id": 43},
                    detail={"degraded": True},
                )
            finally:
                primary_done.set()
            thread.join(timeout=15)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        record.refresh_from_db()
        self.assertEqual(record.status, "passed")
        self.assertEqual(record.detail.get("response", {}).get("run_id"), 42, "追加审计覆盖了原响应")
        self.assertTrue(record.detail.get("degraded"), "追加审计覆盖了退化标记")
        self.assertTrue(record.detail.get("concurrent_attempts"), "审计本身丢了")

    def test_owner_commit_keeps_audit_written_after_its_first_read(self):
        record = self._record("audit-mirror")
        audit_done = threading.Event()
        primary_read = threading.Event()
        local = threading.local()
        errors: list[str] = []
        from django.db.models.query import QuerySet

        original_first = QuerySet.first

        def controlled_first(query):
            result = original_first(query)
            if (
                query.model is GenerationRequest
                and result is not None
                and result.pk == record.pk
                and threading.current_thread().name == "qa-primary"
            ):
                local.reads = getattr(local, "reads", 0) + 1
                if local.reads == 1:
                    primary_read.set()
                    if not audit_done.wait(8):
                        raise AssertionError("审计没有先写入")
            return result

        def primary_worker():
            close_old_connections()
            try:
                request_log.finish(record, outcome="passed", response={"ok": True, "run_id": 7})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            finally:
                close_old_connections()

        with patch.object(QuerySet, "first", new=controlled_first):
            thread = threading.Thread(target=primary_worker, name="qa-primary")
            thread.start()
            self.assertTrue(primary_read.wait(8), "没有进入预期的交错")
            # 归属者已经读到旧 detail（还没提交），此时并发审计写入
            request_log.finish(
                GenerationRequest.objects.get(pk=record.pk), outcome="input_error", owned=False
            )
            audit_done.set()
            thread.join(timeout=15)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        record.refresh_from_db()
        self.assertEqual(record.status, "passed")
        self.assertEqual(record.detail.get("response", {}).get("run_id"), 7)
        self.assertTrue(record.detail.get("concurrent_attempts"), "归属者落终态时把并发审计抹掉了")

    def test_audit_list_is_capped_and_keeps_latest(self):
        record = self._record("audit-cap")
        for index in range(request_log.AUDIT_LIMIT + 5):
            request_log._append_audit(record, key="concurrent_attempts", entry={"seq": index})
        record.refresh_from_db()
        items = record.detail.get("concurrent_attempts")
        self.assertEqual(len(items), request_log.AUDIT_LIMIT)
        self.assertEqual(items[-1]["seq"], request_log.AUDIT_LIMIT + 4)

    def test_rejection_audit_uses_the_same_entry_and_preserves_detail(self):
        trip = Trip.objects.create(owner=self.alice, name="拒绝审计用例", trip_date="2026-10-27")
        record, _created = request_log.start(
            owner=self.alice, trip=trip, mode="initial", source=request_log.SOURCE_MANUAL,
            request_key="audit-rejection", intent={"action": "ga-search", "seed": 7},
        )
        request_log.finish(record, outcome="passed", response={"ok": True, "run_id": 5})
        with self.assertRaises(Exception):
            request_log.start(
                owner=self.alice,
                trip=trip,
                mode="initial",
                source=request_log.SOURCE_MANUAL,
                request_key="audit-rejection",
                intent={"action": "ga-search", "seed": 9},
            )
        record.refresh_from_db()
        self.assertEqual(record.status, "passed")
        self.assertEqual(record.detail.get("response", {}).get("run_id"), 5, "拒绝审计覆盖了原响应")
        self.assertEqual(record.detail["rejected_replays"][-1]["code"], "IDEMPOTENCY_CONFLICT")


class InFlightDuplicateTests(TransactionTestCase):
    """同一请求标识的并发重复请求：返回处理中并留审计，不得把原生成提前定性。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)

    def _ready_trip(self) -> Trip:
        client = Client()
        client.force_login(self.alice)
        return ready_trip(client, self.alice, order="SYN-A", rests=())

    def test_duplicate_ai_request_does_not_finalise_the_original(self):
        trip = self._ready_trip()
        trip.refresh_from_db()

        from aiadapter import AiConfig, DeepSeekClient, MockResponse, MockTransport, PriceTable
        from planning import ai_services

        body = {
            "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"content": json.dumps({"order": ["SYN-A", "SYN-B"]})}}],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
                      "completion_tokens": 50, "total_tokens": 150},
        }
        in_model = threading.Event()
        proceed = threading.Event()
        calls: list[str] = []

        class BlockingTransport(MockTransport):
            def post_json(self, url, headers, payload, **kwargs):
                calls.append("call")
                in_model.set()
                if not proceed.wait(60):
                    raise TimeoutError("Test did not release the first model request")
                return super().post_json(url, headers, payload, **kwargs)

        client = DeepSeekClient(
            AiConfig(api_key="test-key", price_table=PriceTable(version="t", source_date="2026-10-26",
                                                                input_micros_per_million=1, cached_input_micros_per_million=0,
                                                                output_micros_per_million=1)),
            BlockingTransport([MockResponse(body=body)]),
        )
        data = {"expected_revision": trip.revision, "request_key": "inflight-dup", "population": "16",
                "max_generations": "2", "max_submissions": "60", "seed": "7"}
        url = reverse("planning:ai_search", args=[trip.pk])
        statuses: dict[str, int] = {}
        bodies: dict[str, str] = {}
        codes: dict[str, str] = {}
        errors: dict[str, str] = {}
        first_client, duplicate_client = Client(), Client()
        first_client.force_login(self.alice)
        duplicate_client.force_login(self.alice)

        def capture(name, response):
            statuses[name] = response.status_code
            try:
                codes[name] = response.context["error_code"]
                bodies[name] = response.context["error_message"]
            except (KeyError, TypeError):
                bodies[name] = response.content.decode("utf-8", "replace")[-2000:]

        def first_call():
            close_old_connections()
            try:
                capture("first", first_client.post(url, data))
            except Exception as exc:
                errors["first"] = repr(exc)
            finally:
                close_old_connections()

        first = threading.Thread(target=first_call, name="first")
        with patch.object(ai_services, "build_client", return_value=client):
            first.start()
            try:
                self.assertTrue(in_model.wait(30), errors)
                capture("duplicate", duplicate_client.post(url, data))
            finally:
                proceed.set()
                first.join(timeout=60)
        self.assertFalse(first.is_alive(), statuses)
        self.assertFalse(errors, errors)

        self.assertEqual(statuses.get("first"), 302, bodies.get("first"))
        self.assertIn(statuses.get("duplicate"), (302, 409), bodies.get("duplicate"))
        if statuses.get("duplicate") == 409:
            self.assertEqual(codes.get("duplicate"), "AI_IN_FLIGHT", bodies.get("duplicate"))
        self.assertEqual(len(calls), 1, "重复请求又调用了一次模型")
        self.assertEqual(AiBatch.objects.filter(trip=trip).count(), 1)
        self.assertEqual(SearchRun.objects.filter(trip=trip).count(), 1)

        row = GenerationRequest.objects.get(trip=trip, request_key="inflight-dup")
        self.assertNotIn(
            row.status,
            {"input_error", "system_error", "constraint_failed"},
            "重复请求的异常/处理中响应把原生成提前定性了",
        )
        self.assertEqual(row.status, "passed")
