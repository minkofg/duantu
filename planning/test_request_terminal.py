"""请求终态不可改写、分类按真实结论、逐条路线的资料完备性。"""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import patch

from django.urls import reverse

from catalog.models import Place, PlaceVersion
from planning import calc_adapter, request_log, search_services
from planning.models import GenerationOutcome, GenerationRequest, PlanMode, SearchRun
from planning.testutils import T2TestCase

SMALL = {"seed": "7", "population": "16", "max_generations": "2", "max_submissions": "60"}


def add_version_with(**overrides) -> PlaceVersion:
    code = overrides.pop("code", "SYN-A")
    place = Place.objects.get(code=code)
    version = place.latest_version()
    fields = {
        field.name: getattr(version, field.name)
        for field in PlaceVersion._meta.fields
        if field.name not in {"id", "created_at", "version_no"}
    }
    fields.update(overrides)
    fields["version_no"] = version.version_no + 1
    return PlaceVersion.objects.create(**fields)


class OutcomeClassificationTests(T2TestCase):
    """分类必须按实际运行/最终核算结论，不看「请求有没有正常结束」。"""

    def test_no_feasible_is_not_passed(self):
        self.assertEqual(
            request_log.outcome_from_generation({"ok": True, "status": "no_feasible"}),
            GenerationOutcome.NO_FEASIBLE,
        )

    def test_failed_is_not_passed(self):
        self.assertEqual(
            request_log.outcome_from_generation({"ok": True, "status": "failed"}),
            GenerationOutcome.GENERATION_FAILED,
        )

    def test_succeeded_without_preview_is_constraint_failed(self):
        self.assertEqual(
            request_log.outcome_from_generation({"ok": True, "status": "succeeded", "preview_id": None}),
            GenerationOutcome.CONSTRAINT_FAILED,
        )

    def test_succeeded_with_preview_is_passed(self):
        self.assertEqual(
            request_log.outcome_from_generation({"ok": True, "status": "succeeded", "preview_id": 7}),
            GenerationOutcome.PASSED,
        )

    def test_degraded_without_preview_is_not_passed(self):
        self.assertEqual(
            request_log.outcome_from_generation({"ok": True, "status": "degraded", "preview_id": None}),
            GenerationOutcome.CONSTRAINT_FAILED,
        )


class TerminalRecordTests(T2TestCase):
    """终态一经完成不得被重投改写。"""

    def ga(self, trip, data):
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": "terminal-1"}
        payload.update(SMALL)
        for key in list(data.get("__drop__", [])):
            payload.pop(key, None)
        payload.update({key: value for key, value in data.items() if key != "__drop__"})
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), payload)

    def test_success_replay_cannot_be_overwritten(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        self.assertEqual(self.ga(trip, {}).status_code, 302)
        row = GenerationRequest.objects.get(trip=trip, request_key="terminal-1")
        self.assertEqual(row.status, GenerationOutcome.PASSED)
        original_run = row.search_run_id
        runs_before = SearchRun.objects.filter(trip=trip).count()

        # 同 key 同参数但漏传 expected_revision：只能重现原结果
        response = self.ga(trip, {"__drop__": ["expected_revision"]})
        self.assertLess(response.status_code, 500)
        row.refresh_from_db()
        self.assertEqual(row.status, GenerationOutcome.PASSED)
        self.assertEqual(row.search_run_id, original_run)
        self.assertEqual(SearchRun.objects.filter(trip=trip).count(), runs_before, "重投又跑了一次搜索")

    def test_failed_replay_cannot_become_passed(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        first = self.ga(trip, {"__drop__": ["expected_revision"]})
        self.assertGreaterEqual(first.status_code, 400)
        row = GenerationRequest.objects.get(trip=trip, request_key="terminal-1")
        self.assertEqual(row.status, GenerationOutcome.INPUT_ERROR)

        # 真实 HTTP 确认新预算后补上当前 revision 再投同 key：仍然只是原失败
        self.confirm(trip, budget="60.00", rests=())
        trip.refresh_from_db()
        self.ga(trip, {})
        row.refresh_from_db()
        self.assertEqual(row.status, GenerationOutcome.INPUT_ERROR, "旧失败被改写成通过")
        self.assertFalse(SearchRun.objects.filter(trip=trip, request_key="terminal-1").exists())

    def test_zero_budget_no_feasible_is_recorded_as_no_feasible(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        self.confirm(trip, budget="0.00", rests=())
        trip.refresh_from_db()
        self.assertEqual(self.ga(trip, {}).status_code, 302)
        run = SearchRun.objects.get(trip=trip, request_key="terminal-1")
        self.assertEqual(run.status, "no_feasible")
        row = GenerationRequest.objects.get(trip=trip, request_key="terminal-1")
        self.assertEqual(row.status, GenerationOutcome.NO_FEASIBLE)

    def test_missing_request_key_is_recorded_as_input_error(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        response = self.ga(trip, {"__drop__": ["request_key"]})
        self.assertEqual(response.status_code, 400)
        rows = GenerationRequest.objects.filter(trip=trip, owner=self.alice)
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.status, GenerationOutcome.INPUT_ERROR)
        self.assertEqual(row.error_code, "MISSING_REQUEST_KEY")
        self.assertTrue(row.request_key.startswith("audit-"))
        self.assertFalse(SearchRun.objects.filter(trip=trip).exists())

    def test_finish_never_overwrites_a_terminal_record(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        record, _created = request_log.start(
            owner=self.alice, trip=trip, mode=PlanMode.INITIAL, source=request_log.SOURCE_MANUAL,
            request_key="direct-1", intent={"action": "ga-search"},
        )
        request_log.finish(record, outcome=request_log.OUTCOME_PASSED, response={"ok": True, "run_id": 11})
        request_log.finish(record, outcome=request_log.OUTCOME_INPUT_ERROR, error_code="LATE", message="late")
        record.refresh_from_db()
        self.assertEqual(record.status, GenerationOutcome.PASSED)
        self.assertEqual(record.error_code, "")
        self.assertTrue((record.detail or {}).get("ignored_finishes"))

    def test_ai_entry_terminal_replay_returns_original_batch(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from aiadapter import AiConfig, DeepSeekClient, MockResponse, MockTransport, PriceTable
        from planning import ai_services
        from planning.models import AiBatch

        body = {
            "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"content": json.dumps({"order": ["SYN-A", "SYN-B"]})}}],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
                      "completion_tokens": 50, "total_tokens": 150},
        }
        client = DeepSeekClient(
            AiConfig(api_key="test-key", price_table=PriceTable(version="t", source_date="2026-10-26",
                                                                input_micros_per_million=1, cached_input_micros_per_million=0,
                                                                output_micros_per_million=1)),
            MockTransport([MockResponse(body=body)]),
        )
        data = {"expected_revision": trip.revision, "request_key": "ai-terminal", "population": "16",
                "max_generations": "2", "max_submissions": "60", "seed": "7"}
        url = reverse("planning:ai_search", args=[trip.pk])
        with patch.object(ai_services, "build_client", return_value=client):
            first = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        row = GenerationRequest.objects.get(request_key="ai-terminal")
        original_status = row.status
        original_batch = row.ai_batch_id
        batches_before = AiBatch.objects.filter(trip=trip).count()

        # 重投（同 key 同参数）：只能重现原批次，不能再建一个批次
        with patch.object(ai_services, "build_client", side_effect=AssertionError("重投不应再调用模型")):
            second = self.client.post(url, data)
        self.assertEqual(second.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.status, original_status)
        self.assertEqual(row.ai_batch_id, original_batch)
        self.assertEqual(AiBatch.objects.filter(trip=trip).count(), batches_before, "重投又建了一个批次")


class PerRouteReadinessTests(T2TestCase):
    """资料完备性按逐条路线生效：坏的可选候选不拖垮正常路线。"""

    def ga(self, trip, key):
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": key}
        payload.update(SMALL)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), payload)

    def test_closed_optional_candidate_does_not_block_a_good_route(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_version_with(code="SYN-C", closure_rules={"closed_dates": [str(trip.trip_date)]})
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        self.assertEqual(self.ga(trip, "closed-optional").status_code, 302)
        run = SearchRun.objects.get(trip=trip, request_key="closed-optional")
        self.assertEqual(run.status, "succeeded")
        self.assertIsNotNone(run.preview, "正常路线被一个坏的可选候选拖垮了")
        self.assertNotIn("SYN-C", list(run.best_order))
        self.assertTrue(run.preview.result_snapshot.get("formally_passed"))

    def test_closed_must_visit_blocks_ga_and_is_recorded(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_version_with(code="SYN-A", closure_rules={"closed_dates": [str(trip.trip_date)]})
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        self.assertEqual(self.ga(trip, "closed-must").status_code, 302)
        run = SearchRun.objects.get(trip=trip, request_key="closed-must")
        self.assertEqual(run.status, "no_feasible")
        self.assertIsNone(run.preview)
        row = GenerationRequest.objects.get(trip=trip, request_key="closed-must")
        self.assertEqual(row.status, GenerationOutcome.NO_FEASIBLE)

    def test_unknown_rules_on_must_visit_block_ga(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_version_with(code="SYN-A", requires_reservation_status="unknown", rest_allowed_status="unknown")
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        self.assertEqual(self.ga(trip, "unknown-rules").status_code, 302)
        run = SearchRun.objects.get(trip=trip, request_key="unknown-rules")
        self.assertEqual(run.status, "no_feasible")

    def test_unplannable_origin_blocks_ga_and_manual(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        origin = Place.objects.get(code="SYN-O0")
        origin.planning_allowed = False
        origin.save(update_fields=["planning_allowed"])
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        _result, _snapshot, extra = calc_adapter.run_calculation(
            trip=trip, condition=trip.current_condition, order=["SYN-A", "SYN-B"], mode="initial"
        )
        self.assertIn("CATALOG_NOT_PLANNABLE", {item["code"] for item in extra})
        self.assertEqual(self.ga(trip, "bad-origin").status_code, 302)
        run = SearchRun.objects.get(trip=trip, request_key="bad-origin")
        self.assertEqual(run.status, "no_feasible")

    def test_closed_must_visit_cannot_produce_ai_green_preview(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_version_with(code="SYN-A", closure_rules={"closed_dates": [str(trip.trip_date)]})
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        from aiadapter import AiConfig, DeepSeekClient, MockResponse, MockTransport, PriceTable
        from planning import ai_services

        body = {
            "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"content": json.dumps({"order": ["SYN-A", "SYN-B"]})}}],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
                      "completion_tokens": 50, "total_tokens": 150},
        }
        client = DeepSeekClient(
            AiConfig(api_key="test-key", price_table=PriceTable(version="t", source_date="2026-10-26",
                                                                input_micros_per_million=1, cached_input_micros_per_million=0,
                                                                output_micros_per_million=1)),
            MockTransport([MockResponse(body=body)]),
        )
        params, seed = search_services.parse_params(SMALL)
        with patch.object(ai_services, "build_client", return_value=client):
            response, _replayed = ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
                request_key="ai-closed",
            )
        self.assertIsNone(response.get("preview_id"), "闭馆必去点仍产出了可采用结果")
        row = GenerationRequest.objects.get(request_key="ai-closed")
        self.assertNotEqual(row.status, GenerationOutcome.PASSED)

    def test_snapshot_versions_are_used_for_closure_rules(self):
        """执行中冻结 v1 时，不能用 latest v2 的闭馆规则判定。"""

        trip = self.adopted_started_trip(order="SYN-A", rests=())
        add_version_with(code="SYN-A", closure_rules={"closed_dates": [str(trip.trip_date)]})
        trip.refresh_from_db()
        frozen = dict(trip.frozen_versions or {})
        self.assertIn("SYN-A", frozen)
        _result, snapshot, extra = calc_adapter.run_calculation(
            trip=trip, condition=trip.current_condition, order=["SYN-A"], mode="remaining",
            frozen_versions=trip.frozen_versions, frozen_legs=trip.frozen_legs,
        )
        self.assertEqual(snapshot.used_versions.get("SYN-A"), int(frozen["SYN-A"]))
        self.assertNotIn("PLACE_CLOSED_ON_DATE", {item["code"] for item in extra})

    def test_node_blocks_round_trip_and_are_part_of_the_fingerprint(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        add_version_with(code="SYN-A", closure_rules={"closed_dates": [str(trip.trip_date)]})
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        search_input, _snapshot = search_services.compile_search_input(
            trip=trip, condition=trip.current_condition, mode="initial"
        )
        self.assertTrue(search_input.node_blocks)
        from routesearch import serialize

        payload = serialize.input_to_dict(search_input)
        restored = serialize.input_from_dict(payload)
        self.assertEqual(
            [(code, item["code"]) for code, item in restored.node_blocks],
            [(code, item["code"]) for code, item in search_input.node_blocks],
        )
        # 旧快照没有 node_blocks 也能还原（兼容），只是没有逐节点阻断项
        legacy = dict(payload)
        legacy.pop("node_blocks")
        self.assertEqual(serialize.input_from_dict(legacy).node_blocks, ())

        # 逐节点阻断项参与快照指纹：资料完备性变化必须让缓存失效
        full_payload = dict(payload, snapshot_key="")
        legacy_payload = dict(legacy, snapshot_key="")
        self.assertNotEqual(
            serialize.input_from_dict(full_payload).snapshot_key,
            serialize.input_from_dict(legacy_payload).snapshot_key,
            "逐节点阻断项没有参与快照指纹",
        )
