"""Replay browser QA failures at the real provider/view and execution seams."""
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from catalog.models import Place
from .models import AiLedger, IdempotencyRecord, Trip
from .services import pending_order
from .test_ai_adapter import chat_body, config
from .test_assistant_request_budget import response_for
from .test_realdata_business_v8 import ORIGIN, TEST_PASSWORD, V8ImportedCatalogMixin
from .testutils import T2TestCase, assistant_draft_for


class ExplanationRecoveryTests(V8ImportedCatalogMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        page = self.client.get(self.url)
        provider = Mock(return_value={"tool": "explain_multiday_request", "arguments": {
            "departure_date": "2026-11-21", "return_date": "2026-11-23", "origin_code": ORIGIN,
            "lodging_code": ORIGIN, "depart": "08:00", "deadline": "20:30", "budget_yuan": "150",
            "candidate_codes": ["CS-REAL-10", "CS-REAL-32"], "must_visit_codes": ["CS-REAL-10"],
        }})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "三日自驾，动物园必去")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "find_places", "arguments": {
            "query": "CS-REAL-10", "trip_date": "2026-11-21"}})):
            self.page = self.post(page, "查动物园11月21日门票")

    def post(self, page, message):
        return self.client.post(self.url, {"action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],
                                           "message": message})

    def failed_transport(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "assistant_explain_incomplete.json").read_text(encoding="utf-8"))
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "qa-incomplete", "type": "function", "function": fixture}]
        return MockTransport([MockResponse(body=body)])

    def test_recorded_incomplete_explanation_after_refresh_preserves_conditions_and_one_charge(self):
        page = self.client.get(self.url)
        before = assistant_draft_for(self.client).state
        transport, cfg = self.failed_transport(), config()
        key = page.context["request_keys"]["message"]
        version = page.context["draft_version"]
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(page, "你先说说为什么这么安排。")
            self.assertFalse(page.context.get("error"), page.context.get("error"))
            reply = page.context["chat_turns"][-1]["reply"]
            for expected in ("08:00", "20:30", "09:00（默认）", "40.00", "生成后"):
                self.assertIn(expected, reply)
            self.assertEqual(reply.count("40.00"), 1)
            state = assistant_draft_for(self.client).state
            self.assertEqual(state["values"], before["values"])
            self.assertEqual(state["multiday"], before["multiday"])
            self.assertTrue(page.context["can_generate"])
            self.client.post(self.url, {"action": "message", "request_key": key, "message": "你先说说为什么这么安排。"})
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), 1)
        record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=key)
        self.assertEqual(record.response_json["recovered_from"]["error"], "invalid_tool")
        self.assertIn("diagnostic", record.response_json["recovered_from"])

    def test_incomplete_mixed_change_is_not_treated_as_read_only_explanation(self):
        before = assistant_draft_for(self.client).state["values"]
        transport, cfg = self.failed_transport(), config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(self.page, "你先说说为什么这么安排，预算改成75元。")
        self.assertIn("这次回复没能处理好", page.context["error"])
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)
        self.assertEqual(len(transport.calls), 1)

    def test_bad_change_preserves_an_independent_date_query(self):
        before = assistant_draft_for(self.client).state["values"]
        cfg = config()
        for broken in ({"budget_yuan": ["300"]}, {"origin_code": "OUTSIDE-CATALOG", "budget_yuan": 300}):
            transport = MockTransport([response_for([
                ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-22"}),
                ("explain_multiday_request", broken),
            ])])
            with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                  patch("planning.ai_services.load_config", return_value=cfg)):
                self.page = self.post(self.page, "查动物园22号开放吗，预算改成300。")
            self.assertEqual(self.page.context["place_results"][0]["day"].isoformat(), "2026-11-22")
            self.assertContains(self.page, "修改未保存")
            self.assertEqual(assistant_draft_for(self.client).state["values"], before)

    def test_length_limited_explanation_preserves_draft_and_finishes_accounting(self):
        before = assistant_draft_for(self.client).state["values"]
        transport = MockTransport([MockResponse(body=chat_body("未完成", finish_reason="length"))])
        cfg = config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(self.page, "为什么这样安排？")
        self.assertContains(page, "40.00")
        self.assertEqual(assistant_draft_for(self.client).state["values"], before)
        self.assertEqual(len(transport.calls), 1)

    def test_boundary_notice_survives_the_planning_summary_and_refresh(self):
        cfg = config()
        transport = MockTransport([response_for([("explain_multiday_request", {"budget_yuan": 150})])])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(self.page, "两个人预算一共300元，改坐地铁。")
        self.assertContains(page, "暂不支持地铁")
        self.assertContains(page, "单人标准成人门票")
        self.assertEqual(assistant_draft_for(self.client).state["values"]["budget_yuan"], "150")
        self.assertContains(self.client.get(self.url), "暂不支持地铁")

    def test_query_cards_survive_refresh_as_query_time_facts(self):
        Place.objects.get(code="CS-REAL-10").versions.update(ticket_cents=6000)
        page = self.client.get(self.url)
        self.assertContains(page, "查到的景点")
        row = page.context["place_results"][0]
        self.assertEqual(row["ticket"], 4000)
        self.assertEqual(row["day"].isoformat(), "2026-11-21")
        self.assertEqual(row["source_date"], self.page.context["place_results"][0]["source_date"])
        self.assertContains(page, "40.00")

    def test_empty_new_query_replaces_old_cards_instead_of_showing_old_matches(self):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "find_places", "arguments": {
                "query": "不存在的测试景点"}})):
            page = self.post(self.page, "查不存在的测试景点")
        self.assertContains(page, "没有找到这个景点")
        self.assertNotContains(page, "查到的景点")
        self.assertNotContains(self.client.get(self.url), "查到的景点")

    def test_non_query_turn_does_not_repeat_previous_place_query_card(self):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "explain_multiday_request", "arguments": {"budget_yuan": "200"},
        })):
            page = self.post(self.page, "预算改成 200 元")
        self.assertFalse(page.context.get("place_results"))
        self.assertNotContains(page, "查到的景点")
        refreshed = self.client.get(self.url)
        self.assertFalse(refreshed.context.get("place_results"))
        self.assertNotContains(refreshed, "查到的景点")

    def test_failed_query_turn_does_not_show_previous_place_query_card(self):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "find_places", "arguments": {"query": ""},
        })):
            page = self.post(self.page, "帮我查一下")
        self.assertIn("查哪个景点", page.context.get("error") or "")
        self.assertFalse(page.context.get("place_results"))
        self.assertNotContains(page, "查到的景点")
        refreshed = self.client.get(self.url)
        self.assertFalse(refreshed.context.get("place_results"))
        self.assertNotContains(refreshed, "查到的景点")

        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "find_places", "arguments": {"query": "CS-REAL-10", "trip_date": "2026-11-21"},
        })):
            page = self.post(refreshed, "再查一次动物园")
        self.assertContains(page, "查到的景点")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "batch",
            "arguments": {"calls": [
                {"tool": "find_places", "arguments": {"query": "CS-REAL-10", "trip_date": "bad-date"}},
                {"tool": "chat", "arguments": {"reply": "请确认日期。"}},
            ]},
        })):
            page = self.post(page, "查动物园日期格式错了")
        self.assertContains(page, "请确认想查询的日期")
        self.assertFalse(page.context.get("place_results"))
        self.assertNotContains(page, "查到的景点")


class ExecutionAssistantContextTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.adopted_started_trip(order="SYN-A,SYN-B", budget="100", rests=())
        response = self.report(self.trip, current="11:00", current_location_code="SYN-A", place_code="SYN-A",
                               arrive="10:00", visit_start="10:05", leave="11:00", result="completed", payment_yuan="5")
        self.assertEqual(response.status_code, 302)
        self.trip.refresh_from_db()
        self.url = reverse("planning:assistant_trip", args=[self.trip.pk])

    def test_execution_facts_reach_provider_and_remaining_adjustment_can_be_adopted(self):
        captured = {}
        def provider(**kwargs):
            captured.update(kwargs["context"])
            return {"tool": "adjust_remaining", "arguments": {
                "location_code": "SYN-A", "adjust_time": "11:00", "skip_codes": ["SYN-B"]}}
        page = self.client.get(self.url)
        original_plan = self.trip.adopted_plan_id
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.post(self.url, {"action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],
                "message": "SYN-B不去了，我已离开SYN-A，请调整剩余路线"})
        self.assertFalse(page.context.get("error"), page.context.get("error"))
        self.assertIn("execution", captured)
        facts = captured["execution"]
        self.assertEqual(facts["remaining_order"], ["SYN-B"])
        self.assertEqual(facts["completed_codes"], ["SYN-A"])
        self.assertEqual(facts["skippable_codes"], ["SYN-B"])
        self.assertEqual(facts["reported_location_code"], "SYN-A")
        self.assertEqual(facts["reported_time"], "11:00")
        self.assertEqual(facts["payments"][0]["amount_cents"], 500)
        json.dumps(facts)
        adjustment = page.context["adjustment"]
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.adopted_plan_id, original_plan)
        response = self.client.post(reverse("execution:adjust", args=[self.trip.pk]), {
            "request_key": adjustment["request_key"] + "-adjust", "expected_revision": self.trip.revision,
            **adjustment["form_values"], "skip_codes": adjustment["skip_codes"],
        })
        self.assertEqual(response.status_code, 302)
        self.trip.refresh_from_db()
        preview = self.trip.previews.latest("pk")
        self.assertTrue(preview.result_snapshot["formally_passed"])
        self.assertEqual(self.trip.adopted_plan_id, original_plan)
        adopted = self.client.post(reverse("planning:guided_adopt", args=[self.trip.pk]), {
            "request_key": "apply-assistant-adjustment", "expected_revision": self.trip.revision, "preview_id": preview.pk})
        self.assertEqual(adopted.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(pending_order(self.trip), [])
        self.assertEqual(self.trip.visits.get(place__code="SYN-A").result, "completed")
        self.assertEqual(self.trip.payments.get().amount_cents, 500)

    def test_completed_stop_gets_specific_feedback_instead_of_generic_skip_error(self):
        page = self.client.get(self.url)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "adjust_remaining", "arguments": {
                "location_code": "SYN-A", "adjust_time": "11:00", "skip_codes": ["SYN-A"]}})):
            page = self.client.post(self.url, {"action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],
                "message": "这里不去了"})
        self.assertContains(page, "已完成")
        self.assertEqual(pending_order(self.trip), ["SYN-B"])
        self.assertEqual(self.trip.visits.count(), 1)

    def send_adjustment(self, message, arguments):
        page = self.client.get(self.url)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "adjust_remaining", "arguments": arguments,
        })):
            return self.client.post(self.url, {
                "action": "message", "request_key": page.context["request_keys"]["message"],
                "draft_version": page.context["draft_version"], "message": message,
            })

    def test_unknown_position_requires_an_explicit_choice(self):
        type(self.trip).objects.filter(pk=self.trip.pk).update(reported_location=None)
        page = self.send_adjustment("跳过第二站", {"skip_codes": ["SYN-B"]})
        self.assertContains(page, '<option value="" selected>请选择当前位置</option>', html=True)
        self.assertContains(page, 'name="location_code" required')

    def test_adjustment_turns_merge_clear_and_keep_history_after_progress(self):
        self.send_adjustment("跳过第二站", {"skip_codes": ["SYN-B"]})
        page = self.send_adjustment("预计15:00离开", {"adjust_leave": "15:00"})
        self.assertEqual(page.context["adjustment"]["skip_codes"], ["SYN-B"])
        self.assertEqual(page.context["adjustment"]["form_values"]["adjust_leave"], "15:00")
        page = self.send_adjustment("撤销调整", {"skip_codes": []})
        self.assertNotContains(page, "预览调整后的路线")
        self.send_adjustment("还是跳过第二站", {"skip_codes": ["SYN-B"]})
        self.report(self.trip, request_key="new-position", current="11:15", current_location_code="SYN-A")
        page = self.client.get(self.url)
        self.assertNotContains(page, "预览调整后的路线")
        self.assertContains(page, "还是跳过第二站")

    def test_model_retry_across_seconds_reuses_the_existing_result(self):
        from .assistant_tools import interpret
        from .assistant_deepseek import interpret as deepseek

        moment = timezone.make_aware(datetime.combine(self.trip.trip_date, datetime.min.time()))
        response = {"tool": "adjust_remaining", "arguments": {"skip_codes": ["SYN-B"]}}
        kwargs = dict(user=self.alice, trip=self.trip, message="跳过第二站", values={},
                      catalog={}, request_key="cross-second")
        with (self.settings(ITINERARY_ASSISTANT_PROVIDER=deepseek),
              patch("planning.assistant_tools.timezone.localtime", return_value=moment) as clock,
              patch("planning.assistant_deepseek._call", return_value=response) as model):
            first = interpret(**kwargs)
            clock.return_value = moment.replace(second=1)
            self.assertEqual(interpret(**kwargs), first)
        self.assertEqual(model.call_count, 1)


class AssistantFullChainBrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    def _run_lifecycle(self, width):
        import subprocess
        museum, park = "CS-REAL-04", "CS-REAL-32"
        script = Path(__file__).with_name("assistant_lifecycle_browser.cjs")
        cfg = config()
        responses = [
            response_for([("plan_trip", {
                "trip_date": "2026-11-28", "origin_code": ORIGIN,
                "depart": "08:00", "deadline": "20:00", "budget_yuan": "200",
                "candidate_codes": [museum, park],
            })]),
            response_for([("find_places", {"query": museum, "trip_date": "2026-11-28"})]),
            response_for([("plan_trip", {"budget_yuan": "300"})]),
            response_for([("find_places", {"query": museum, "trip_date": "2026-11-28"})]),
            response_for([("find_places", {"query": ""})]),
            response_for([("adjust_remaining", {
                "location_code": ORIGIN, "adjust_time": "08:00",
                "adjust_leave": "14:30", "skip_codes": [park],
            })]),
        ]
        transport = MockTransport(responses)
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(
                ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD, str(width)],
                capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), len(responses))
        for call in transport.calls:
            wire_bytes = len(json.dumps(call["payload"], ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(wire_bytes, 24000)
        trip = Trip.objects.get(owner=self.user)
        self.assertEqual(trip.adopted_plan.order, [museum])
        self.assertEqual(trip.estimated_leave_sod, 14 * 3600 + 30 * 60)

    def test_lifecycle_desktop_1440(self):
        self._run_lifecycle(1440)

    def test_lifecycle_mobile_390(self):
        self._run_lifecycle(390)
