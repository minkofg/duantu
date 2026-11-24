"""TDD regressions for Issue #13 (T5): mixed-tool fault tolerance and strict read-only fallback."""
import json
from unittest.mock import Mock, patch

from django.test import TestCase
from django.urls import reverse

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from .models import AiBudget, AiLedger, IdempotencyRecord
from .test_ai_adapter import chat_body, config
from .test_assistant import DeepSeekAssistantTests
from .test_assistant_request_budget import response_for
from .test_realdata_business_v8 import ORIGIN, V8ImportedCatalogMixin
from .testutils import assistant_draft_for


class MixedToolFaultToleranceTests(V8ImportedCatalogMixin, TestCase):
    send_model = DeepSeekAssistantTests.send_model

    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        self.page = self.send_model(
            self.client.get(self.url),
            "11月21日从五一广场出发，08:00出发，20:00返回，预算100，想去长沙生态动物园和湖南烈士公园",
            [("plan_trip", {
                "trip_date": "2026-11-21",
                "origin_code": ORIGIN,
                "depart": "08:00",
                "deadline": "20:00",
                "budget_yuan": "100",
                "candidate_codes": ["CS-REAL-10", "CS-REAL-32"],
            })],
        )

    def post_message(self, page, message):
        return self.client.post(self.url, {
            "action": "message",
            "request_key": page.context["request_keys"]["message"],
            "draft_version": page.context["draft_version"],
            "message": message,
        })

    def test_ac1_numeric_and_whitespace_budget_with_query_succeeds(self):
        cfg = config()
        for raw_budget, spoken, expected in (
            (300, "300", "300"),
            (250.0, "250", "250"),
            (250.5, "250.5", "250.5"),
            (" 180 ", "180", "180"),
        ):
            with self.subTest(raw_budget=raw_budget):
                transport = MockTransport([response_for([
                    ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
                    ("plan_trip", {"budget_yuan": raw_budget}),
                ])])
                with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                      patch("planning.ai_services.load_config", return_value=cfg)):
                    self.page = self.post_message(self.page, f"查动物园门票，预算改成{spoken}")
                self.assertFalse(self.page.context.get("error"), self.page.context.get("error"))
                self.assertEqual(self.page.context["place_results"][0]["ticket"], 4000)
                self.assertEqual(assistant_draft_for(self.client).state["values"]["budget_yuan"], expected)

    def test_ac1_invalid_modification_names_unsaved_fields_while_query_survives(self):
        before = assistant_draft_for(self.client).state["values"]
        cfg = config()
        transport = MockTransport([response_for([
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
            ("plan_trip", {"budget_yuan": ["300"], "depart": "09:00"}),
        ])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "查动物园门票，早上9点出发，预算改成300")
        self.assertEqual(page.context["place_results"][0]["ticket"], 4000)
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("未保存", reply)
        self.assertIn("单人门票预算", reply)
        self.assertIn("出发时间", reply)
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)

    def test_ac1_associated_changes_are_atomic_when_one_change_tool_fails(self):
        before = assistant_draft_for(self.client).state["values"]
        cfg = config()
        transport = MockTransport([response_for([
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
            ("plan_trip", {"budget_yuan": "300"}),
            ("explain_multiday_request", {"lodging_code": 12345}),
        ])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "查动物园门票，预算改300，住宿改一下")
        self.assertEqual(page.context["place_results"][0]["ticket"], 4000)
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("未保存", reply)
        self.assertIn("单人门票预算", reply)
        self.assertIn("住宿附近的地点", reply)
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)

    def test_ac2_missing_required_param_is_intercepted_before_dispatch(self):
        cfg = config()
        page = self.page
        for calls in (
            [("find_places", {})],
            [("chat", {})],
            [("find_places", {}), ("plan_trip", {"budget_yuan": "300"})],
        ):
            with self.subTest(calls=calls):
                before = assistant_draft_for(self.client).state["values"]
                transport = MockTransport([response_for(calls)])
                with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                      patch("planning.ai_services.load_config", return_value=cfg),
                      patch("planning.assistant_tools.find_places", side_effect=AssertionError("should not dispatch")) as finder,
                      patch("planning.assistant_tools.plan_suggestion", side_effect=AssertionError("should not dispatch")) as planner):
                    page = self.post_message(page, "帮我查一下")
                finder.assert_not_called()
                planner.assert_not_called()
                self.assertIn("这次回复没能处理好", page.context["error"])
                self.assertEqual(assistant_draft_for(self.client).state["values"], before)

    def test_ac2_batch_missing_required_param_with_provider_is_blocked_before_dispatch(self):
        before = assistant_draft_for(self.client).state["values"]
        provider = Mock(return_value={
            "tool": "batch",
            "arguments": {"calls": [
                {"tool": "plan_trip", "arguments": {"budget_yuan": "300"}},
                {"tool": "find_places", "arguments": {}},
            ]},
        })
        with (self.settings(ITINERARY_ASSISTANT_PROVIDER=provider),
              patch("planning.assistant_tools.find_places", side_effect=AssertionError("should not dispatch")) as finder,
              patch("planning.assistant_tools.plan_suggestion", side_effect=AssertionError("should not dispatch")) as planner):
            page = self.post_message(self.page, "查一下并把预算改300")
        finder.assert_not_called()
        planner.assert_not_called()
        self.assertTrue(page.context.get("error"))
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)

    def test_batch_readonly_and_chat_preserve_reply_without_plan_reply_override(self):
        cfg = config()
        # Case 1: batch with discarded change only executes read-only query; must keep notice + query, not plan_reply.
        transport = MockTransport([response_for([
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
            ("plan_trip", {"budget_yuan": ["300"]}),
        ])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "查动物园门票，预算改300")
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("未保存", reply)
        self.assertIn("40.00", reply)
        self.assertNotIn("安排整理好了", reply)

        # Case 2: batch with chat + find_places must keep chat_reply and query result, not plan_reply.
        transport = MockTransport([response_for([
            ("chat", {"reply": "好的，帮你查到动物园信息了。"}),
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
        ])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(page, "查动物园，顺便聊聊")
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("好的，帮你查到动物园信息了。", reply)
        self.assertIn("40.00", reply)
        self.assertNotIn("安排整理好了", reply)
        refreshed = self.client.get(self.url)
        self.assertEqual(refreshed.context["chat_turns"][-1]["reply"], reply)

    def test_batch_discarded_change_excludes_valid_chat_from_unsaved_labels(self):
        cfg = config()
        transport = MockTransport([response_for([
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
            ("chat", {"reply": "我先帮你查一下。"}),
            ("plan_trip", {"budget_yuan": ["300"]}),
        ])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "查动物园门票，预算改300")
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("单人门票预算", reply)
        self.assertNotIn("出游条件", reply)
        self.assertIn("40.00", reply)


class StrictReadOnlyExplanationAndTruncationTests(V8ImportedCatalogMixin, TestCase):
    send_model = DeepSeekAssistantTests.send_model

    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        page = self.send_model(
            self.client.get(self.url),
            "11月21日从五一广场出发，08:00出发，20:00返回，预算100，想去长沙生态动物园和湖南烈士公园，动物园必去",
            [("plan_trip", {
                "trip_date": "2026-11-21",
                "origin_code": ORIGIN,
                "depart": "08:00",
                "deadline": "20:00",
                "budget_yuan": "100",
                "candidate_codes": ["CS-REAL-10", "CS-REAL-32"],
                "must_visit_codes": ["CS-REAL-10"],
            })],
        )
        self.page = self.send_model(
            page,
            "查动物园11月21日门票",
            [("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"})],
        )

    def post_message(self, page, message):
        return self.client.post(self.url, {
            "action": "message",
            "request_key": page.context["request_keys"]["message"],
            "draft_version": page.context["draft_version"],
            "message": message,
        })

    def test_ac3_pure_explanation_requests_keep_draft_100_percent_readonly_even_with_candidate_mutations(self):
        cfg = config()
        page = self.page
        prompts = (
            "为什么这样安排？",
            "为什么把动物园排最后？",
            "为什么把长沙生态动物园排在最后",
            "为什么先去湖南烈士公园？",
            "解释一下当前的安排思路",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                before_values = dict(assistant_draft_for(self.client).state["values"])
                before_uncertain = list(assistant_draft_for(self.client).state.get("uncertain_fields", []))
                transport = MockTransport([response_for([
                    ("plan_trip", {
                        "candidate_codes": ["CS-REAL-01"],
                        "recommended_codes": ["CS-REAL-01"],
                        "budget_yuan": "999",
                        "trip_date": "2026-11-25",
                    }),
                ])])
                with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                      patch("planning.ai_services.load_config", return_value=cfg)):
                    page = self.post_message(page, prompt)
                self.assertFalse(page.context.get("error"), page.context.get("error"))
                state = assistant_draft_for(self.client).state
                self.assertEqual(state["values"], before_values)
                self.assertEqual(state.get("uncertain_fields", []), before_uncertain)
                reply = page.context["chat_turns"][-1]["reply"]
                self.assertIn("08:00", reply)
                self.assertIn("40.00", reply)

        before_values = dict(assistant_draft_for(self.client).state["values"])
        provider = Mock(return_value={
            "tool": "plan_trip",
            "arguments": {"recommended_codes": ["CS-REAL-01"], "budget_yuan": "1"},
        })
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post_message(page, "为什么把某站排最后？")
        self.assertFalse(page.context.get("error"), page.context.get("error"))
        self.assertEqual(assistant_draft_for(self.client).state["values"], before_values)

    def test_ac4_length_truncation_recovers_pure_explanation_with_facts_diagnostic_and_single_charge(self):
        cfg = config()
        before = assistant_draft_for(self.client).state["values"]
        before_ledger_count = AiLedger.objects.filter(stage="assistant-tools").count()
        key = self.page.context["request_keys"]["message"]
        body = chat_body("我先说明一下为什么", finish_reason="length")
        body["choices"][0]["message"]["tool_calls"] = [{
            "id": "trunc_1",
            "type": "function",
            "function": {"name": "plan_trip", "arguments": '{"reply": "原因'},
        }]
        transport = MockTransport([MockResponse(body=body)])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "为什么把动物园排最后？")
            # Idempotent replay with the same key must not send another outbound request or charge twice.
            self.client.post(self.url, {
                "action": "message",
                "request_key": key,
                "draft_version": self.page.context["draft_version"],
                "message": "为什么把动物园排最后？",
            })
        self.assertFalse(page.context.get("error"), page.context.get("error"))
        reply = page.context["chat_turns"][-1]["reply"]
        for fact in ("08:00", "20:00", "100", "40.00", "生成后"):
            self.assertIn(fact, reply)
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), before_ledger_count + 1)
        ledger = AiLedger.objects.filter(stage="assistant-tools").latest("pk")
        self.assertEqual((ledger.status, ledger.settled_micros), ("settled", 300))
        record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=key)
        self.assertEqual(record.response_json["recovered_from"]["error"], "invalid_tool")
        self.assertEqual(record.response_json["recovered_from"]["diagnostic"]["reason"], "finish_reason=length")

    def test_ac4_length_truncation_on_mixed_change_still_rejects_and_keeps_draft(self):
        cfg = config()
        before = assistant_draft_for(self.client).state["values"]
        before_ledger_count = AiLedger.objects.filter(stage="assistant-tools").count()
        key = self.page.context["request_keys"]["message"]
        body = chat_body("", finish_reason="length")
        body["choices"][0]["message"]["tool_calls"] = [{
            "id": "trunc_mixed",
            "type": "function",
            "function": {"name": "plan_trip", "arguments": '{"budget_yuan": "75'},
        }]
        transport = MockTransport([MockResponse(body=body)])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "为什么把动物园排最后，预算改成75元")
        self.assertIn("这次回复没能处理好", page.context["error"])
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), before_ledger_count + 1)
        ledger = AiLedger.objects.filter(stage="assistant-tools").latest("pk")
        self.assertEqual((ledger.status, ledger.settled_micros), ("settled", 300))
        record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=key)
        self.assertEqual(record.response_json["error"], "invalid_tool")
        self.assertEqual(record.response_json["diagnostic"]["reason"], "finish_reason=length")

    def test_ac5_error_messages_point_to_active_ui_without_removed_manual_form_guidance(self):
        cfg = config(max_input_bytes=100)
        transport = MockTransport([response_for([("chat", {"reply": "unused"})])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post_message(self.page, "你好")
        err = page.context["error"]
        self.assertIn("出游条件已保留", err)
        for forbidden in ("手动条件", "手动填写", "本地算法", "请缩短"):
            self.assertNotIn(forbidden, err)

        with self.settings(ITINERARY_ASSISTANT_PROVIDER=None):
            page = self.post_message(page, "继续安排")
        err = page.context["error"]
        self.assertIn("助手暂不可用", err)
        for forbidden in ("继续填写条件", "本地算法", "手动条件", "手动填写"):
            self.assertNotIn(forbidden, err)

        from datetime import date
        from catalog.models import Place
        from .models import ConditionVersion, Trip, TripStatus

        origin = Place.objects.get(code=ORIGIN)
        trip = Trip.objects.create(
            owner=self.user,
            name="执行中行程",
            trip_date=date(2026, 11, 21),
            status=TripStatus.IN_PROGRESS,
        )
        condition = ConditionVersion.objects.create(
            trip=trip,
            version_no=1,
            origin=origin,
            trip_date=date(2026, 11, 21),
            depart_sod=8 * 3600,
            deadline_sod=20 * 3600,
            budget_cents=10000,
            candidate_codes=["CS-REAL-10", "CS-REAL-32"],
            must_visit_codes=["CS-REAL-10"],
        )
        trip.current_condition = condition
        trip.save(update_fields=["current_condition"])
        trip_url = reverse("planning:assistant_trip", args=[trip.pk])
        trip_page = self.client.get(trip_url)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=None):
            trip_page = self.client.post(trip_url, {
                "action": "message",
                "request_key": trip_page.context["request_keys"]["message"],
                "draft_version": trip_page.context["draft_version"],
                "message": "调整路线",
            })
        self.assertIn("助手暂不可用", trip_page.context["error"])
        self.assertNotIn("手动操作", trip_page.context["error"])
        self.assertIn("返回行程", trip_page.context["error"])


class UnconditionalDraftQueryHistoryFallbackTests(V8ImportedCatalogMixin, TestCase):
    def test_query_then_chat_then_truncated_explanation_uses_query_evidence(self):
        url = reverse("planning:assistant")
        cfg = config()
        page = self.client.get(url)
        trunc_body = chat_body("我先说明", finish_reason="length")
        trunc_body["choices"][0]["message"]["tool_calls"] = [{
            "id": "trunc_uncond",
            "type": "function",
            "function": {"name": "plan_trip", "arguments": '{"reply": "原因'},
        }]
        transport = MockTransport([
            response_for([("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"})]),
            response_for([("chat", {"reply": "好的，先记下。"})]),
            MockResponse(body=trunc_body),
        ])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            for msg in ("查动物园11月21日门票", "好的知道了", "为什么这样安排？"):
                page = self.client.post(url, {
                    "action": "message",
                    "request_key": page.context["request_keys"]["message"],
                    "draft_version": page.context["draft_version"],
                    "message": msg,
                })
                self.assertFalse(page.context.get("error"), page.context.get("error"))
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("40.00", reply)
        self.assertIn("长沙生态动物园", reply)
        self.assertTrue(page.context["chat_turns"][-1]["explanation"])
