"""行程助手 Django 入口测试：澄清、patch 确认、AI 辅助 GA、独立建议、预算、归属与降级。

模型调用一律通过服务端注入的 mock 传输完成（生产路径不接受请求字段切换 mock）。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections, models as dj_models
from django.test import Client, TransactionTestCase
from django.urls import reverse

from aiadapter import AiConfig, DeepSeekClient, MockResponse, MockTransport, PriceTable, Usage
from planning import ai_budget, ai_services, search_services
from planning.errors import DomainError
from planning.models import (
    AiBatch,
    AiBatchStatus,
    AiCall,
    AiBudget,
    AiLedger,
    AiPatchStatus,
    SearchRun,
    Trip,
)
from planning.test_concurrency import run_parallel
from planning.testutils import (
    PASSWORD,
    T2TestCase,
    import_catalog,
    make_users,
    seed_candidates,
)
from planning.testutils import ready_trip as make_ready_trip

SMALL = {"population": 16, "max_generations": 6, "max_submissions": 300, "seed": 20261025}
PRICE = dict(
    price_version="test-peak",
    price_source_date="2026-10-26",
    input_micros_per_million=2_000_000,
    cached_input_micros_per_million=40_000,
    output_micros_per_million=8_000_000,
)


def chat_body(content, *, usage=None, finish_reason="stop") -> dict:
    return {
        "model": "deepseek-flash",
        "choices": [
            {"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}
        ],
        "usage": usage
        if usage is not None
        else {
            "prompt_tokens": 100,
            "prompt_cache_hit_tokens": 20,
            "prompt_cache_miss_tokens": 80,
            "completion_tokens": 50,
            "total_tokens": 150,
        },
    }


def response(payload) -> MockResponse:
    return MockResponse(body=chat_body(json.dumps(payload, ensure_ascii=False)))


def mock_client(*responses):
    return DeepSeekClient(ai_services.ai_config(), MockTransport(list(responses)))


def set_price(**overrides) -> None:
    AiBudget.current()
    AiBudget.objects.filter(pk=1).update(**{**PRICE, **overrides})


def clear_price() -> None:
    AiBudget.current()
    AiBudget.objects.filter(pk=1).update(price_version="", price_source_date="")


def no_key_client(*responses):
    """live 传输但无 Key：验证「无 Key 不联网、也不产生虚构调用」。"""

    from aiadapter import AiConfig, PriceTable

    cfg = AiConfig(api_key="", price_table=PriceTable(version="t", source_date="2026-10-26",
                                                      input_micros_per_million=1, cached_input_micros_per_million=0,
                                                      output_micros_per_million=1))
    return DeepSeekClient(cfg, *responses) if responses else DeepSeekClient(cfg)


class AiStatusTests(T2TestCase):
    def test_without_key_the_workbench_says_so_and_stays_usable(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("系统内 DeepSeek", html)
        self.assertIn("当前不可用", html)
        self.assertIn("不影响纯 GA、人工核算、表单与实际事实保存", html)
        self.assertIn("AI 辅助生成方案", html)

    def test_status_reports_key_price_and_budget_separately(self):
        status = ai_services.ai_status()
        self.assertFalse(status["has_key"])
        self.assertFalse(status["price_configured"])
        self.assertFalse(status["live_available"])
        self.assertTrue(any("Key" in item for item in status["blockers"]))
        self.assertEqual(status["budget"]["budget_cents"], 1000)

    def test_page_does_not_expose_implementation_jargon(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        html = self.client.get(reverse("planning:trip_detail", args=[trip.pk])).content.decode("utf-8")
        self.assertNotIn("聊天原文只是数据", html)
        self.assertIn("方案不自动采用", html)


class AiClarifyTests(T2TestCase):
    def clarify(self, trip, client, text="预算加到 80", key="ai-clarify"):
        trip.refresh_from_db()
        with patch.object(ai_services, "build_client", return_value=client):
            return ai_services.propose_condition_patch(
                user=self.alice, trip=trip, expected_revision=trip.revision, user_text=text, request_key=key
            )

    def apply(self, trip, patch_id, key="ai-apply"):
        trip.refresh_from_db()
        return ai_services.apply_condition_patch(
            user=self.alice, trip=trip, patch_id=patch_id, expected_revision=trip.revision, request_key=key
        )[0]

    def test_patch_is_proposed_but_condition_is_not_written(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        version_before = trip.current_condition.version_no
        result, replayed = self.clarify(
            trip, mock_client(response({"patch": {"budget_cents": 8000}, "questions": []}))
        )
        self.assertTrue(result["ok"])
        self.assertFalse(replayed)
        patch_row = trip.condition_patches.first()
        self.assertEqual(patch_row.status, AiPatchStatus.PENDING)
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.version_no, version_before, "澄清阶段不能写条件")

        page = self.client.get(reverse("planning:ai_patch_detail", args=[trip.pk, patch_row.pk]))
        self.assertContains(page, "差异卡")
        self.assertContains(page, "8000")

    def test_chat_works_before_any_condition_is_confirmed(self):
        trip = self.create_trip()
        result, _ = self.clarify(
            trip,
            mock_client(response({"patch": {}, "questions": ["请确认起点、出发时间和预算。"]})),
            text="我想安排一天旅游，请帮我整理条件",
            key="first-chat",
        )
        self.assertTrue(result.get("questions") or result.get("patch_id"), "首次澄清无入口")
        trip.refresh_from_db()
        self.assertIsNone(trip.current_condition_id, "首次澄清不能写条件")

    def test_confirming_the_patch_creates_a_new_condition_version(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        before = trip.current_condition.version_no
        result, _ = self.clarify(trip, mock_client(response({"patch": {"budget_cents": 8000}, "questions": []})))
        applied = self.apply(trip, result["patch_id"])
        self.assertTrue(applied["ok"])
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.version_no, before + 1)
        self.assertEqual(trip.current_condition.budget_cents, 8000)
        patch_row = trip.condition_patches.first()
        patch_row.refresh_from_db()
        self.assertEqual(patch_row.status, AiPatchStatus.APPLIED)

    def test_omitted_fields_keep_current_values(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        old = trip.current_condition
        result, _ = self.clarify(trip, mock_client(response({"patch": {"budget_cents": 7000}, "questions": []})))
        self.apply(trip, result["patch_id"])
        trip.refresh_from_db()
        new = trip.current_condition
        for name in ("candidate_codes", "must_visit_codes", "depart_sod", "deadline_sod", "interest_tags"):
            self.assertEqual(getattr(new, name), getattr(old, name), name + " 未表达变更却被修改")

    def test_date_patch_changes_trip_and_condition_date_atomically(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(
            trip, mock_client(response({"patch": {"date": "2026-10-27"}})), text="日期改为2026年10月27日，其他不变"
        )
        self.apply(trip, result["patch_id"])
        trip.refresh_from_db()
        self.assertEqual(str(trip.trip_date), "2026-10-27")
        self.assertEqual(str(trip.current_condition.trip_date), "2026-10-27")

    def test_rest_interval_patch_can_be_reviewed_and_confirmed(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(
            trip, mock_client(response({"patch": {"rest_intervals": [[43200, 46800]]}})), text="休息改为12点到13点"
        )
        self.assertTrue(result["ok"])
        patch_row = trip.condition_patches.first()
        self.assertTrue(patch_row.diff_rows, "休息差异卡不能为空")
        self.assertIn("12:00-13:00", patch_row.diff_rows[0]["after"])
        self.apply(trip, result["patch_id"])
        trip.refresh_from_db()
        self.assertEqual([list(item[:2]) for item in trip.current_condition.rest_intervals], [[43200, 46800]])

    def test_stale_patch_is_refused_and_marked(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(trip, mock_client(response({"patch": {"budget_cents": 8000}, "questions": []})))
        self.confirm(trip, budget="60.00", rests=())
        trip.refresh_from_db()
        with self.assertRaises(DomainError):
            ai_services.apply_condition_patch(
                user=self.alice,
                trip=trip,
                patch_id=result["patch_id"],
                expected_revision=trip.revision,
                request_key="ai-apply-stale",
            )
        patch_row = trip.condition_patches.first()
        patch_row.refresh_from_db()
        self.assertEqual(patch_row.status, AiPatchStatus.STALE)

    def test_model_reply_is_visible_on_the_patch_card_and_workbench(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(
            trip,
            mock_client(
                response({"patch": {"budget_cents": 8000}, "questions": ["带老人吗？"], "reply": "已按你说的把预算加到 80 元。"})
            ),
        )
        self.assertTrue(result["ok"])
        patch_page = self.client.get(reverse("planning:ai_patch_detail", args=[trip.pk, result["patch_id"]]))
        self.assertContains(patch_page, "模型回复：")
        self.assertContains(patch_page, "已按你说的把预算加到 80 元。")
        self.assertContains(patch_page, "带老人吗？")

        workbench = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertContains(workbench, "模型回复：")
        self.assertContains(workbench, "已按你说的把预算加到 80 元。")

    def test_rest_interval_diff_renders_readable_text(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(
            trip, mock_client(response({"patch": {"rest_intervals": [[43200, 46800]]}})), text="休息改为12点到13点"
        )
        page = self.client.get(reverse("planning:ai_patch_detail", args=[trip.pk, result["patch_id"]]))
        html = page.content.decode("utf-8")
        self.assertEqual(page.status_code, 200, "休息 patch 差异卡 500")
        self.assertIn("12:00-13:00", html)
        self.assertNotIn("TypeError", html)

    def test_invalid_patch_from_model_is_rejected_and_kept_as_failure(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(trip, mock_client(response({"patch": {"candidates": ["SYN-Z"]}})), key="bad-patch")
        self.assertFalse(result["ok"])
        batch = trip.ai_batches.first()
        self.assertEqual(batch.status, AiBatchStatus.FAILED)
        self.assertEqual(trip.condition_patches.count(), 0)

    def test_finished_trip_cannot_be_written_by_ai(self):
        trip = self.adopted_started_trip(rests=())
        self.finish(trip, "finish-ai")
        trip.refresh_from_db()
        page = self.client.post(
            reverse("planning:ai_clarify", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "ai-clarify-finished", "text": "改预算"},
        )
        self.assertEqual(page.status_code, 409)
        self.assertEqual(trip.condition_patches.count(), 0)

    def test_same_key_with_different_long_text_is_rejected(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        prefix = "其他不变，" + ("请保留原条件。" * 40)
        self.clarify(
            trip, mock_client(response({"patch": {"budget_cents": 6000}})), text=prefix + "预算60元", key="long"
        )
        with self.assertRaises(DomainError):
            self.clarify(
                trip, mock_client(response({"patch": {"budget_cents": 7000}})), text=prefix + "预算70元", key="long"
            )

    def test_no_key_clarification_does_not_fabricate_model_calls(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        result, _ = self.clarify(trip, no_key_client(), key="no-key")
        batch = trip.ai_batches.get(pk=result["batch_id"])
        self.assertFalse(result["ok"])
        self.assertEqual(batch.attempts, 0, "无网络调用却记为一次模型尝试")
        self.assertEqual(batch.calls.count(), 0, "无 Key 产生虚构调用")
        self.assertEqual(batch.status, AiBatchStatus.FAILED)


class AiSearchTests(T2TestCase):
    def search(self, trip, client, key="ai-search"):
        trip.refresh_from_db()
        params, seed = search_services.parse_params(
            {"seed": "7", "population": "20", "max_generations": "2", "max_submissions": "60"}
        )
        with patch.object(ai_services, "build_client", return_value=client):
            return ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed, request_key=key
            )

    def test_ai_assisted_search_creates_batch_run_and_preview_without_adopting(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(response({"order": ["SYN-A", "SYN-B"], "reason": "顺路"}))
        self.search(trip, client, key="ai-search-1")
        self.assertEqual(len(client.transport.calls), 1)
        batch = trip.ai_batches.first()
        self.assertEqual(batch.status, AiBatchStatus.SUCCEEDED)
        self.assertEqual(batch.attempts, 1)
        self.assertEqual(batch.calculations, 1)
        self.assertEqual(batch.first_pass_stage, "attempt-1")
        self.assertTrue(batch.search_run_id)
        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id, "AI 生成不能自动采用")

    def test_second_attempt_is_used_after_the_first_fails(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        client = mock_client(
            response({"order": ["SYN-A", "SYN-Z"]}), response({"order": ["SYN-A"], "reason": "修正后"})
        )
        self.search(trip, client, key="ai-search-2")
        batch = trip.ai_batches.first()
        self.assertEqual(batch.attempts, 2)
        self.assertEqual([row["status"] for row in batch.candidates], ["rejected", "passed"])
        self.assertEqual(batch.first_pass_stage, "attempt-2")

    def test_three_timeouts_do_not_calculate_fake_candidates(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        client = mock_client(*[MockResponse(raise_timeout=True) for _ in range(3)])
        self.search(trip, client, key="ai-search-3")
        self.assertEqual(len(client.transport.calls), 3)
        batch = trip.ai_batches.first()
        self.assertEqual(batch.attempts, 3)
        self.assertEqual(batch.calculations, 0, "超时不能计成已核算")
        self.assertEqual(batch.calls.count(), 3)
        self.assertTrue(batch.degradation_reason)

    def test_raw_failed_response_is_preserved(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        client = mock_client(*[MockResponse(raw_text="REVIEW-RAW-INVALID-JSON") for _ in range(3)])
        self.search(trip, client, key="ai-search-raw")
        batch = trip.ai_batches.first()
        text = " ".join(batch.calls.values_list("response_excerpt", flat=True))
        self.assertIn("REVIEW-RAW-INVALID-JSON", text, "HTTP 响应解析失败后原响应被丢弃")

    def test_missing_must_visit_retains_failure_and_derived_seed(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(*[response({"order": ["SYN-B"]}) for _ in range(3)])
        self.search(trip, client, key="ai-search-4")
        batch = trip.ai_batches.first()
        self.assertTrue(batch.derived_seeds, "合法但缺必去的原候选未形成派生种子")
        self.assertFalse(batch.first_pass_stage, "原始失败被改写为原始通过")
        self.assertTrue(all("SYN-A" in row["order"] for row in batch.derived_seeds))
        self.assertTrue(all(row.get("status") != "passed" for row in batch.candidates))

    def test_legal_return_only_candidate_stops_after_one_attempt(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip,
            "completed-before-ai",
            current="12:00",
            current_location_code="SYN-A",
            place_code="SYN-A",
            arrive="10:00",
            visit_start="10:00",
            leave="12:00",
            result="completed",
            payment_yuan="30",
        )
        client = mock_client(*[response({"order": []}) for _ in range(3)])
        self.search(trip, client, key="return-only-ai")
        self.assertEqual(len(client.transport.calls), 1, "合法仅返程候选被拒后额外调用模型")
        batch = trip.ai_batches.first()
        self.assertEqual(batch.candidates[0]["order"], [])
        self.assertEqual(batch.candidates[0]["status"], "passed")

    def test_missing_forecast_is_preflighted_before_paying(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip,
            "active-no-forecast",
            current="10:30",
            current_location_code="SYN-A",
            place_code="SYN-A",
            arrive="10:00",
            visit_start="10:00",
            payment_yuan="30",
        )
        client = mock_client(*[response({"order": ["SYN-B"]}) for _ in range(3)])
        with self.assertRaises(DomainError):
            self.search(trip, client, key="active-ai-no-forecast")
        self.assertEqual(len(client.transport.calls), 0, "缺少预计离开的已知阻断仍消耗模型尝试")

    def test_without_key_it_degrades_to_pure_ga_and_still_runs(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.search(trip, no_key_client(), key="nokey")
        batch = trip.ai_batches.first()
        self.assertEqual(batch.status, AiBatchStatus.DEGRADED)
        self.assertEqual(batch.attempts, 0)
        self.assertEqual(batch.calls.count(), 0, "无 Key 时不应有模型调用")
        self.assertTrue(batch.search_run_id, "退化后仍要产出纯 GA 结果")
        self.assertTrue(batch.degradation_reason)

    def test_stale_request_is_rejected_before_the_model_call(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        client = mock_client(response({"order": ["SYN-A"]}))
        params, seed = search_services.parse_params({"seed": "7", "population": "20", "max_generations": "2"})
        with patch.object(ai_services, "build_client", return_value=client):
            with self.assertRaises(DomainError):
                ai_services.run_ai_assisted_search(
                    user=self.alice,
                    trip=trip,
                    expected_revision=trip.revision - 1,
                    params=params,
                    seed=seed,
                    request_key="stale-preflight",
                )
        self.assertEqual(len(client.transport.calls), 0, "明显过期请求仍先调用模型消耗额度")

    def test_idempotency_survives_initial_to_running(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(response({"order": ["SYN-A", "SYN-B"]}))
        first, _ = self.search(trip, client, key="cross-state")
        batch = AiBatch.objects.get(pk=first["batch_id"])
        self.assertEqual(self.adopt(trip, batch.search_run.preview_id, "adopt-cross").status_code, 302)
        self.assertEqual(self.start(trip, "start-cross").status_code, 302)
        second, replayed = self.search(trip, client, key="cross-state")
        self.assertEqual(second["batch_id"], first["batch_id"])
        self.assertTrue(replayed)
        self.assertEqual(len(client.transport.calls), 1, "状态变化后同键重放又调用了模型")

    def test_inflight_same_key_never_starts_a_second_model_call(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        network: list[str] = []
        inner = mock_client(response({"order": ["SYN-A", "SYN-B"]}))
        original_post = inner.transport.post_json

        def counting_post(*args, **kwargs):
            network.append("second-request")
            return original_post(*args, **kwargs)

        inner.transport.post_json = counting_post
        outer = self

        class Reenter(MockTransport):
            def post_json(self, *args, **kwargs):
                network.append("first-request")
                try:
                    outer.search(trip, inner, key="inflight-same")
                except Exception:  # noqa: BLE001 - 正确实现应以「处理中」拒绝第二次请求
                    pass
                return super().post_json(*args, **kwargs)

        client = DeepSeekClient(ai_services.ai_config(), Reenter([response({"order": ["SYN-A", "SYN-B"]})]))
        self.search(trip, client, key="inflight-same")
        self.assertEqual(network, ["first-request"], "同键进行中请求又调用了一次模型")

    def test_configured_key_echo_never_persists(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        from aiadapter import AiConfig

        secret = "test-only-review-key"
        base = ai_services.ai_config()
        client = DeepSeekClient(
            AiConfig(api_key=secret, price_table=base.price_table),
            MockTransport([response({"order": ["SYN-A", "SYN-B"], "reason": "echo " + secret})]),
        )
        self.search(trip, client, key="key-echo")
        batch = trip.ai_batches.first()
        evidence = json.dumps(
            {
                "candidates": batch.candidates,
                "derived": batch.derived_seeds,
                "calls": list(batch.calls.values("request_excerpt", "response_excerpt")),
                "response": batch.response,
            },
            ensure_ascii=False,
        )
        self.assertNotIn(secret, evidence, "已配置 Key 被回显后未脱敏持久化")

    def test_ga_generations_do_not_call_the_model(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(response({"order": ["SYN-A", "SYN-B"]}))
        self.search(trip, client, key="generations")
        batch = trip.ai_batches.first()
        self.assertLessEqual(batch.calls.count(), 3, "模型调用只发生在候选阶段")
        self.assertGreater(batch.search_run.counts["submissions"], 0)

    def test_timing_is_measured_per_stage(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(response({"order": ["SYN-A", "SYN-B"]}))
        self.search(trip, client, key="timing")
        batch = trip.ai_batches.first()
        for key in ("model_ms", "candidate_calc_ms", "ga_ms", "total_ms"):
            self.assertIn(key, batch.timing)
        self.assertGreaterEqual(batch.timing["total_ms"], batch.timing["model_ms"])

    def test_prompt_carries_the_calculation_facts(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        client = mock_client(response({"order": ["SYN-A", "SYN-B"]}))
        self.search(trip, client, key="prompt-facts")
        context = client.transport.calls[0]["payload"]["messages"][1]["content"]
        for token in ("门票", "游玩", "开放", "需预约", "可休息", "有向路段", "返程截止秒"):
            self.assertIn(token, context, f"候选提示缺少核算事实：{token}")


class AiSuggestionTests(T2TestCase):
    def suggest(self, trip, client, key="ai-suggest", text="给点建议"):
        trip.refresh_from_db()
        with patch.object(ai_services, "build_client", return_value=client):
            return ai_services.run_standalone_suggestion(
                user=self.alice, trip=trip, expected_revision=trip.revision, user_text=text, request_key=key
            )

    def test_suggestion_returns_at_most_three_without_starting_ga(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        runs_before = SearchRun.objects.count()
        client = mock_client(
            response({"items": [{"order": ["SYN-A"], "reason": "一"}, {"order": ["SYN-B"], "reason": "二"}]})
        )
        result, _ = self.suggest(trip, client)
        self.assertTrue(result["ok"])
        batch = trip.ai_batches.first()
        self.assertEqual(batch.kind, "suggestion")
        self.assertEqual(len(batch.candidates), 2)
        self.assertIsNone(batch.search_run_id, "独立建议不启动 GA")
        self.assertEqual(SearchRun.objects.count(), runs_before)

    def test_more_than_three_items_is_truncated_with_a_diagnostic(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        items = [{"order": [code]} for code in ("SYN-A", "SYN-B", "SYN-C", "SYN-D")]
        result, _ = self.suggest(trip, mock_client(response({"items": items})), key="suggest-truncate")
        self.assertEqual(len(result["items"]), 3)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["dropped"], 1)

    def test_changed_basis_rejects_the_suggestion(self):
        trip = self.ready_trip(order="SYN-A", rests=())

        class Changing(MockTransport):
            def post_json(self, *args, **kwargs):
                Trip.objects.filter(pk=trip.pk).update(revision=dj_models.F("revision") + 1)
                return super().post_json(*args, **kwargs)

        client = DeepSeekClient(ai_services.ai_config(), Changing([response({"items": [{"order": ["SYN-A"]}]})]))
        with patch.object(ai_services, "build_client", return_value=client):
            with patch.object(search_services, "run_measured_search", side_effect=AssertionError("建议自动启动 GA")):
                result, _ = ai_services.run_standalone_suggestion(
                    user=self.alice,
                    trip=trip,
                    expected_revision=trip.revision,
                    user_text="调整建议",
                    request_key="changed-suggest",
                )
        batch = AiBatch.objects.get(pk=result["batch_id"])
        self.assertIn(batch.status, {AiBatchStatus.REJECTED, AiBatchStatus.FAILED})
        self.assertIsNone(batch.search_run_id)


class AiBatchDisplayTests(T2TestCase):
    """费用显示：按真实微元字段渲染，已知/合法零/未知三种情况都不能静默缺失。"""

    def _batch_with_calls(self, rows):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        batch = AiBatch.objects.create(
            owner=self.alice,
            trip=trip,
            kind="initial",
            status=AiBatchStatus.SUCCEEDED,
            condition_version=trip.current_condition,
            trip_revision=trip.revision,
            request_key="display-fixture",
        )
        for index, row in enumerate(rows, start=1):
            AiCall.objects.create(
                batch=batch,
                stage="candidate",
                attempt_no=index,
                model_id="deepseek-flash",
                prompt_version="t4-1.0.0",
                usage={"prompt_tokens": 100, "cached_tokens": 20, "completion_tokens": 50, "known": True},
                estimated_micros=row["estimated_micros"],
                settled_micros=row["settled_micros"],
                cost_basis=row["cost_basis"],
                status="ok",
                source="mock",
            )
        return trip, batch

    @staticmethod
    def _rows(html: str) -> list[list[str]]:
        body = html.split("调用留痕")[1].split("<tbody>")[1].split("</tbody>")[0]
        rows = []
        for chunk in body.split("<tr>")[1:]:
            cells = []
            for piece in chunk.split("<td")[1:]:
                text = piece.split(">", 1)[1] if ">" in piece else piece
                cells.append(text.split("</td>")[0].strip())
            if cells:
                rows.append(cells)
        return rows

    def test_known_zero_and_unknown_micros_render_correctly(self):
        trip, batch = self._batch_with_calls(
            [
                {"estimated_micros": 6000, "settled_micros": 561, "cost_basis": "estimate"},
                {"estimated_micros": 6000, "settled_micros": 0, "cost_basis": "estimate"},
                {"estimated_micros": 6000, "settled_micros": None, "cost_basis": "reserved"},
            ]
        )
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        rows = self._rows(html)
        self.assertEqual(len(rows), 3)

        # 已知非零：预留 6000、用量估算 561，口径是估算
        self.assertEqual(rows[0][5], "6000")
        self.assertEqual(rows[0][6], "561")
        self.assertEqual(rows[0][7], "用量估算")

        # 合法零：必须显示 0，不能是 —
        self.assertEqual(rows[1][6], "0", "合法的 0 被静默显示成缺失")

        # 未知：显示 —，口径说明是保守占用
        self.assertEqual(rows[2][6], "—", "未知用量不能补 0")
        self.assertEqual(rows[2][7], "保守占用（用量未知）")

    def test_fee_headers_and_wording_are_accurate(self):
        trip, batch = self._batch_with_calls(
            [{"estimated_micros": 6000, "settled_micros": 561, "cost_basis": "estimate"}]
        )
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        for token in ("预留（微元）", "用量估算（微元）", "费用口径", "1 元 = 1 000 000 微元", "不代表账户实扣", "合法 0 显示 0"):
            self.assertIn(token, html, f"费用文案缺少：{token}")
        for stale in ("实际(分)", "实际（分）", "estimated_cents", "actual_cents"):
            self.assertNotIn(stale, html, f"仍在引用旧的费用字段/表头：{stale}")

    def test_batch_summary_shows_micros_and_yuan_but_not_unknown_as_zero(self):
        trip, batch = self._batch_with_calls(
            [{"estimated_micros": 6000, "settled_micros": 2_000_000, "cost_basis": "estimate"}]
        )
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.assertIn("本批次用量估算（微元）", html)
        self.assertIn("2000000", html)
        self.assertIn("2.000000", html, "微元换算成元的结果缺失")

        AiCall.objects.filter(batch=batch).update(settled_micros=None)
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        summary = html.split("本批次用量估算（微元）")[1].split("</dd>")[0]
        self.assertIn("—", summary, "用量未知时批次合计不能补 0")

    def test_empty_batch_shows_no_usage_estimate(self):
        trip, batch = self._batch_with_calls([])
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("本批次没有模型调用", html)
        summary = html.split("本批次用量估算（微元）")[1].split("</dd>")[0]
        self.assertIn("—", summary)


class _FakeLiveForTests(MockTransport):
    """live 外观的脚本化传输：只走人工响应，不发真实网络请求。"""

    name = "live"

    def post_json(self, url, headers, payload, *, timeout, max_bytes, connect_timeout=None):
        from aiadapter.transport import RawCall

        self.calls.append({"url": url, "headers": dict(headers), "payload": payload})
        scripted = self.responses.pop(0) if self.responses else MockResponse(status_code=500, raw_text="{}")
        text = scripted.as_text()
        return RawCall(
            source="live",
            status_code=scripted.status_code,
            body_text=text,
            truncated=False,
            duration_ms=1,
            request_excerpt="",
            request_id="test-live",
            error_code="" if scripted.status_code == 200 else "AI_HTTP_ERROR",
        )


class AiPriceSnapshotTests(TransactionTestCase):
    """价格快照传递：文件/环境价表生效、数据库价表为空时，账项必须绑定本次实际价表。

    全部用人工配置与人工 usage；不读真实 Key、不联网。
    """

    #: 官方核验快照的高峰档（微元/百万 token）
    PEAK = PriceTable(
        version="test-peak",
        source_date="2026-10-26",
        input_micros_per_million=2_000_000,
        cached_input_micros_per_million=40_000,
        output_micros_per_million=8_000_000,
    )

    def setUp(self):
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        # 数据库价表保持为空：模拟「文件/环境价表已配置」的正常支持路径
        AiBudget.current()
        AiBudget.objects.filter(pk=1).update(
            price_version="",
            price_source_date="",
            input_micros_per_million=0,
            cached_input_micros_per_million=0,
            output_micros_per_million=0,
            budget_micros=1000 * ai_budget.MICROS_PER_CENT,
            reserved_micros=0,
            spent_micros=0,
        )

    def test_real_config_is_masked_in_tests(self):
        config = ai_services.ai_config()
        self.assertFalse(config.has_key, "测试环境读到了真实 Key")
        self.assertFalse(config.price_table.configured)

    def test_ledger_snapshot_comes_from_the_reservation_not_the_empty_budget(self):
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1000, max_output_tokens=500, price=self.PEAK
        )
        self.assertTrue(ai_budget.reserve(reservation))
        ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
        self.assertEqual(ledger.price_version, "test-peak", "账项价格快照仍从空数据库价表拷贝")
        self.assertEqual(ledger.price_source_date, "2026-10-26")
        self.assertEqual(ledger.input_micros_per_million, 2_000_000)
        self.assertEqual(ledger.cached_input_micros_per_million, 40_000)
        self.assertEqual(ledger.output_micros_per_million, 8_000_000)

    def test_known_usage_is_estimated_with_the_effective_peak_price(self):
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1000, max_output_tokens=500, price=self.PEAK
        )
        self.assertTrue(ai_budget.reserve(reservation))
        usage = Usage(
            prompt_tokens=360, cached_tokens=0, miss_tokens=360, completion_tokens=40,
            total_tokens=400, consistent=True,
        )
        self.assertTrue(usage.known)
        micros = ai_budget.micros_from_usage(reservation=reservation, usage=usage)
        self.assertEqual(micros, 1040, "360×2 + 0×0.04 + 40×8 = 1040 微元")
        outcome = ai_budget.settle(reservation=reservation, actual_micros=micros, usage=usage)
        self.assertEqual(outcome["cost_basis"], ai_budget.COST_ESTIMATE)
        ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
        self.assertEqual(ledger.settled_micros, 1040)
        self.assertEqual(AiBudget.current().spent_micros, 1040)

    def test_global_price_change_does_not_alter_an_existing_ledger(self):
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1000, max_output_tokens=500, price=self.PEAK
        )
        self.assertTrue(ai_budget.reserve(reservation))
        AiBudget.objects.filter(pk=1).update(
            price_version="changed", price_source_date="2026-11-01",
            input_micros_per_million=9_000_000, output_micros_per_million=9_000_000,
        )
        usage = Usage(
            prompt_tokens=360, cached_tokens=0, miss_tokens=360, completion_tokens=40,
            total_tokens=400, consistent=True,
        )
        self.assertEqual(
            ai_budget.micros_from_usage(reservation=reservation, usage=usage), 1040, "结算重读了当前全局价表"
        )
        self.assertEqual(AiLedger.objects.get(call_uid=reservation.call_uid).price_version, "test-peak")

    def test_unknown_usage_still_keeps_the_conservative_occupation(self):
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1000, max_output_tokens=500, price=self.PEAK
        )
        self.assertTrue(ai_budget.reserve(reservation))
        self.assertIsNone(ai_budget.micros_from_usage(reservation=reservation, usage=None))
        outcome = ai_budget.settle(reservation=reservation, actual_micros=None, usage=None)
        self.assertEqual(outcome["cost_basis"], ai_budget.COST_RESERVED)
        budget = AiBudget.current()
        self.assertEqual(budget.spent_micros, reservation.micros, "未知用量仍按保守占用结算")
        self.assertEqual(budget.reserved_micros, 0)

    def test_status_reports_the_effective_price_config(self):
        status = ai_services.ai_status()
        self.assertFalse(status["price_configured"], "测试环境没有生效价表时不应声称已配置")
        self.assertIn("价格表", "".join(status["blockers"]))

        with patch.object(ai_services, "load_config") as loader:
            loader.return_value = ai_services.ai_config().__class__(price_table=self.PEAK, api_key="")
            status = ai_services.ai_status()
        self.assertTrue(status["price_configured"], "顶层价格状态没有反映实际生效配置")
        self.assertEqual(status["budget"]["effective_price_version"], "test-peak")
        self.assertEqual(status["budget"]["effective_price_source"], "server-config")

    def test_ai_search_ledger_uses_the_client_price_table(self):
        """AI 搜索路径：客户端价表生效、数据库价表为空时，账项快照也必须是客户端价表。"""

        http = Client()
        http.force_login(self.alice)
        trip = make_ready_trip(http, self.alice, order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        transport = _FakeLiveForTests([
            MockResponse(body=chat_body(json.dumps({"order": ["SYN-A", "SYN-B"]}, ensure_ascii=False)))
        ])
        client = DeepSeekClient(AiConfig(api_key="test-only-snapshot-key", price_table=self.PEAK), transport)
        params, seed = search_services.parse_params(
            {"seed": "7", "population": "16", "max_generations": "2", "max_submissions": "60"}
        )
        with patch.object(ai_services, "build_client", return_value=client):
            ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                params=params, seed=seed, request_key="price-snapshot",
            )
        ledger = AiLedger.objects.filter(stage="candidate").first()
        self.assertIsNotNone(ledger)
        self.assertEqual(ledger.price_version, "test-peak", "AI 搜索路径的账项快照为空")
        self.assertEqual(ledger.input_micros_per_million, 2_000_000)
        # usage 100/20/50：未命中 80×2 + 命中 20×0.04 + 输出 50×8 = 560.8 → 向上取整 561 微元
        self.assertEqual(ledger.settled_micros, 561, "完整 usage 未按实际价表估算")
        self.assertEqual(ledger.cost_basis, ai_budget.COST_ESTIMATE)


class AiTimingSyncTests(T2TestCase):
    """三种入口的端到端耗时一致：`duration_ms` 与已记录的 `timing.total_ms` 同步，且包含模型等待。"""

    DELAY = 0.05

    def _slow(self, payload) -> MockResponse:
        return MockResponse(body=chat_body(json.dumps(payload, ensure_ascii=False)), delay_seconds=self.DELAY)

    def _assert_synced(self, batch: AiBatch, label: str):
        self.assertIn("total_ms", batch.timing, f"{label} 缺少分阶段计时")
        self.assertEqual(batch.duration_ms, batch.timing["total_ms"], f"{label} 的 duration_ms 未与 total_ms 同步")
        self.assertGreaterEqual(batch.duration_ms, 40, f"{label} 的人工延迟没有计入端到端耗时")
        self.assertGreaterEqual(batch.timing["model_ms"], 40, f"{label} 的人工延迟没有计入模型耗时")
        self.assertGreaterEqual(batch.duration_ms, batch.timing["model_ms"])

    def test_clarify_duration_includes_the_model_wait(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        with patch.object(
            ai_services, "build_client",
            return_value=mock_client(self._slow({"patch": {"budget_cents": 6000}, "reply": "好"})),
        ):
            ai_services.propose_condition_patch(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                user_text="预算 60", request_key="timing-clarify",
            )
        batch = trip.ai_batches.get(request_key="timing-clarify")
        self._assert_synced(batch, "澄清")

    def test_suggestion_duration_includes_the_model_wait(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        with patch.object(
            ai_services, "build_client",
            return_value=mock_client(self._slow({"items": [{"order": ["SYN-A"], "reason": "近"}], "reply": "建议"})),
        ):
            ai_services.run_standalone_suggestion(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                user_text="给点建议", request_key="timing-suggest",
            )
        batch = trip.ai_batches.get(request_key="timing-suggest")
        self._assert_synced(batch, "独立建议")

    def test_search_duration_still_includes_the_model_wait(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        client = mock_client(self._slow({"order": ["SYN-A", "SYN-B"]}))
        params, seed = search_services.parse_params(
            {"seed": "7", "population": "16", "max_generations": "2", "max_submissions": "60"}
        )
        with patch.object(ai_services, "build_client", return_value=client):
            ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                params=params, seed=seed, request_key="timing-search",
            )
        batch = trip.ai_batches.get(request_key="timing-search")
        self._assert_synced(batch, "生成")
        self.assertGreaterEqual(batch.duration_ms, batch.search_run.duration_ms)

    def test_duration_is_rendered_on_the_batch_page(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        with patch.object(
            ai_services, "build_client",
            return_value=mock_client(self._slow({"patch": {"budget_cents": 6000}, "reply": "好"})),
        ):
            ai_services.propose_condition_patch(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                user_text="预算 60", request_key="timing-render",
            )
        batch = trip.ai_batches.get(request_key="timing-render")
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.assertIn(f"<dd class=\"col-5\">{batch.duration_ms} ms", html)
        self.assertNotIn("0 ms（非性能承诺）", html, "页面仍把已记录的耗时显示成 0")


class AiPermissionTests(T2TestCase):
    def _make_batch(self, trip, key="ai-own"):
        trip.refresh_from_db()
        with patch.object(ai_services, "build_client", return_value=mock_client(response({"order": ["SYN-A"]}))):
            params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
            ai_services.run_ai_assisted_search(
                user=self.alice,
                trip=trip,
                expected_revision=trip.revision,
                params=params,
                seed=seed,
                request_key=key,
            )
        return trip.ai_batches.first()

    def test_other_user_cannot_read_or_write_ai_records(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        batch = self._make_batch(trip)
        other = Client()
        other.force_login(self.bob)
        self.assertEqual(other.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk])).status_code, 404)
        self.assertEqual(other.get(reverse("planning:ai_batches", args=[trip.pk])).status_code, 404)
        self.assertEqual(
            other.post(
                reverse("planning:ai_search", args=[trip.pk]), {"expected_revision": 0, "request_key": "x"}
            ).status_code,
            404,
        )

    def test_get_is_not_allowed_on_write_endpoints(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        for name in ("ai_clarify", "ai_search", "ai_suggest"):
            self.assertEqual(self.client.get(reverse(f"planning:{name}", args=[trip.pk])).status_code, 405)

    def test_admin_does_not_get_private_batches(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        batch = self._make_batch(trip, key="ai-admin")
        admin = User.objects.create_superuser("ai-admin", password=PASSWORD)
        admin_client = Client()
        admin_client.force_login(admin)
        self.assertEqual(
            admin_client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk])).status_code, 404
        )

    def test_missing_request_key_is_rejected(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        page = self.client.post(
            reverse("planning:ai_search", args=[trip.pk]), {"expected_revision": trip.revision, **SMALL}
        )
        self.assertEqual(page.status_code, 400)
        self.assertEqual(trip.ai_batches.count(), 0)

    def test_unstarted_draft_with_ai_records_can_still_be_deleted(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        with patch.object(
            ai_services, "build_client", return_value=mock_client(response({"patch": {"budget_cents": 6000}}))
        ):
            ai_services.propose_condition_patch(
                user=self.alice,
                trip=trip,
                expected_revision=trip.revision,
                user_text="预算 60",
                request_key="delete-with-ai",
            )
        self.assertTrue(trip.ai_batches.exists())
        trip.refresh_from_db()
        self.client.raise_request_exception = False
        res = self.client.post(reverse("planning:delete", args=[trip.pk]), {"expected_revision": trip.revision})
        self.assertEqual(res.status_code, 302, "AI 记录外键保护破坏未开始草稿删除")
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())


class AiBudgetTests(TransactionTestCase):
    def setUp(self):
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        set_price()
        AiBudget.objects.filter(pk=1).update(
            budget_micros=1000 * ai_budget.MICROS_PER_CENT, reserved_micros=0, spent_micros=0
        )

    def tearDown(self):
        clear_price()

    def reservation(self, *, tokens=1):
        return ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=tokens, max_output_tokens=tokens
        )

    def test_reservation_and_settlement_use_micros(self):
        reservation = self.reservation(tokens=1)
        self.assertEqual(reservation.micros, 10)
        self.assertTrue(ai_budget.reserve(reservation))
        self.assertEqual(AiBudget.current().reserved_micros, 10)
        outcome = ai_budget.settle(reservation=reservation, actual_micros=10)
        self.assertTrue(outcome["settled"])
        budget = AiBudget.current()
        self.assertEqual(budget.reserved_micros, 0)
        self.assertEqual(budget.spent_micros, 10)
        self.assertEqual(budget.spent_cents, 0)

    def test_settle_is_idempotent_for_the_same_call(self):
        reservation = self.reservation()
        self.assertTrue(ai_budget.reserve(reservation))
        ai_budget.settle(reservation=reservation, actual_micros=10)
        before = AiBudget.current()
        snapshot = (before.reserved_micros, before.spent_micros)
        outcome = ai_budget.settle(reservation=reservation, actual_micros=10)
        self.assertFalse(outcome["settled"], "同一调用被重复结算")
        after = AiBudget.current()
        self.assertEqual((after.reserved_micros, after.spent_micros), snapshot)
        self.assertGreaterEqual(after.reserved_micros, 0)

    def test_tiny_costs_are_aggregated_before_cent_rounding(self):
        for _ in range(100):
            reservation = self.reservation()
            self.assertTrue(ai_budget.reserve(reservation))
            ai_budget.settle(reservation=reservation, actual_micros=10)
        budget = AiBudget.current()
        self.assertEqual(budget.spent_micros, 1000)
        self.assertLessEqual(budget.spent_cents, 1, "逐调用整分取整夸大微额成本 100 倍")

    def test_unknown_usage_keeps_the_conservative_reservation(self):
        reservation = self.reservation(tokens=1000)
        self.assertTrue(ai_budget.reserve(reservation))
        outcome = ai_budget.settle(reservation=reservation, actual_micros=None)
        self.assertEqual(outcome["cost_basis"], ai_budget.COST_RESERVED)
        budget = AiBudget.current()
        self.assertEqual(budget.spent_micros, reservation.micros, "未知用量按保守占用结算，不补零")
        self.assertEqual(budget.reserved_micros, 0)

    def test_budget_exhaustion_blocks_further_reservations(self):
        AiBudget.objects.filter(pk=1).update(budget_micros=0)
        reservation = self.reservation(tokens=1000)
        self.assertGreater(reservation.micros, 0)
        self.assertFalse(ai_budget.reserve(reservation))
        budget = AiBudget.current()
        self.assertEqual(budget.reserved_micros, 0)
        self.assertFalse(reservation.reserved, "预留失败不能标记为已占用")

    def test_settle_of_an_unreserved_call_changes_nothing(self):
        reservation = self.reservation()
        outcome = ai_budget.settle(reservation=reservation, actual_micros=10)
        self.assertFalse(outcome["settled"])
        budget = AiBudget.current()
        self.assertEqual(budget.spent_micros, 0)
        self.assertEqual(budget.reserved_micros, 0)

    def test_concurrent_reservations_cannot_overrun(self):
        AiBudget.objects.filter(pk=1).update(budget_micros=30)
        self.assertEqual(self.reservation().micros, 10)

        def reserve_once():
            # 每个并发请求有自己的 Reservation（同一对象代表同一次调用，重复 reserve 幂等）
            own = ai_budget.estimate_reservation(
                budget=AiBudget.current(), input_token_upper_bound=1, max_output_tokens=1
            )
            return ai_budget.reserve(own)

        results, errors = run_parallel([reserve_once for _ in range(4)])
        budget = AiBudget.current()
        accepted = sum(1 for item in results if item)
        self.assertLessEqual(budget.reserved_micros, 30, f"并发预留超出预算：{results} {errors}")
        self.assertEqual(accepted * 10, budget.reserved_micros, f"成功次数与占用额度不一致：{results} {errors}")
        self.assertGreaterEqual(accepted, 1, f"并发下至少要有一次成功：{results} {errors}")
        self.assertEqual(AiLedger.objects.count(), accepted, "只有成功的预留才登记账项")

    def test_ledger_records_the_price_snapshot_per_call(self):
        reservation = self.reservation()
        self.assertTrue(ai_budget.reserve(reservation))
        ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
        self.assertEqual(ledger.price_version, "test-peak")
        self.assertEqual(ledger.input_micros_per_million, 2_000_000)
        clear_price()
        AiBudget.objects.filter(pk=1).update(input_micros_per_million=999)
        usage = type(
            "U", (), {"known": True, "prompt_tokens": 100, "cached_tokens": 0, "completion_tokens": 50}
        )()
        micros = ai_budget.micros_from_usage(reservation=reservation, usage=usage)
        self.assertEqual(micros, 100 * 2 + 50 * 8, "结算重读了可变价表")


class AiConcurrentRequestTests(TransactionTestCase):
    """真实 SQLite + 多线程：同键并发只能有一次模型调用。"""

    def setUp(self):
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        set_price()

    def tearDown(self):
        clear_price()

    def test_same_key_from_two_threads_calls_the_model_once(self):
        http = Client()
        http.force_login(self.alice)
        trip = make_ready_trip(http, self.alice, order="SYN-A,SYN-B", rests=())
        transport = MockTransport([response({"order": ["SYN-A", "SYN-B"]})])
        client = DeepSeekClient(ai_services.ai_config(), transport)
        params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
        barrier = threading.Barrier(2)
        results: list[str] = []
        failures = []

        def worker():
            try:
                barrier.wait(timeout=20)
                ai_services.run_ai_assisted_search(
                    user=self.alice,
                    trip=trip,
                    expected_revision=trip.revision,
                    params=params,
                    seed=seed,
                    request_key="concurrent-same",
                )
                results.append("ok")
            except Exception as exc:  # noqa: BLE001 - 进行中/冲突都是可接受结果
                results.append(type(exc).__name__)
                import traceback
                failures.append("".join(traceback.format_exception(exc)))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        # Patching the same process-global callable in separate threads can
        # restore it while the other request still needs it, or leak the mock.
        with patch.object(ai_services, "build_client", return_value=client):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            self.assertTrue(all(not thread.is_alive() for thread in threads), results)

        self.assertLessEqual(len(transport.calls), 1, f"同键并发调用了多次模型：{results}")
        self.assertEqual(AiBatch.objects.filter(trip=trip).count(), 1, f"同键并发建了多条批次：{results}")
        self.assertIn("ok", results, f"两个线程都没成功：{results}\n" + "\n".join(failures))
