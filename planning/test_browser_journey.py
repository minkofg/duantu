"""Replay browser QA failures at the real provider/view and execution seams."""
import json
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import TestCase
from django.urls import reverse

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from catalog.models import Place
from .models import AiBudget, AiLedger, IdempotencyRecord, Trip
from .services import pending_order
from .test_ai_adapter import chat_body, config
from .test_realdata_business import ORIGIN, V8ImportedCatalogMixin
from .testutils import T2TestCase


class ExplanationRecoveryTests(V8ImportedCatalogMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")
        page = self.client.get(self.url)
        provider = Mock(return_value={"tool": "update_plan", "arguments": {
            "departure_date": "2026-11-21", "return_date": "2026-11-23", "origin_code": ORIGIN,
            "lodging_code": ORIGIN, "depart": "08:00", "deadline": "20:30", "budget_yuan": "150",
            'add_candidates': ["CS-REAL-10", "CS-REAL-32"], 'add_must_visit': ["CS-REAL-10"],
        }})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "三日自驾，动物园必去")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "find_places", "arguments": {
            "query": "CS-REAL-10", "trip_date": "2026-11-21"}})):
            self.page = self.post(page, "查动物园11月21日门票")

    def post(self, page, message):
        return self.client.post(self.url, {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
                                           "message": message}, follow=True)

    def failed_transport(self):
        fixture = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "assistant_explain_incomplete.json").read_text(encoding="utf-8"))
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "qa-incomplete", "type": "function", "function": fixture}]
        return MockTransport([MockResponse(body=body)])

    def test_recorded_incomplete_explanation_after_refresh_preserves_conditions_and_one_charge(self):
        page = self.client.get(self.url)
        before = self.client.session["itinerary_assistant_new"]
        transport, cfg = self.failed_transport(), config()
        key = page.context["form_key"]
        version = page.context["draft_version"]
        spent = AiBudget.current().spent_micros
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(page, "你先说说为什么这么安排。")
            self.assertFalse(page.context.get("error"), page.context.get("error"))
            reply = page.context["chat_turns"][-1]["reply"]
            for expected in ("08:00", "20:30", "09:00（默认）", "40.00", "生成后"):
                self.assertIn(expected, reply)
            self.assertEqual(reply.count("40.00"), 1)
            state = self.client.session["itinerary_assistant_new"]
            self.assertEqual(state["values"], before["values"])
            self.assertEqual(state["multiday"], before["multiday"])
            self.assertTrue(page.context["can_generate"])
            repeated = self.client.post(self.url, {"action": "message", "request_key": key,
                "draft_version": version, "message": "你先说说为什么这么安排。"})
            self.assertRedirects(repeated, self.url)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), 1)
        record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=key)
        self.assertEqual(record.response_json["recovered_from"]["error"], "invalid_tool")
        diagnostic = record.response_json["recovered_from"]["diagnostic"]
        self.assertIn("JSON", diagnostic["reason"])
        self.assertEqual(diagnostic["finish_reason"], "tool_calls")
        self.assertIn("qa-incomplete", json.dumps(diagnostic))
        self.assertEqual(AiBudget.current().spent_micros - spent, 300)
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertEqual(AiLedger.objects.get(stage="assistant-tools").status, "settled")

    def test_incomplete_mixed_change_is_not_treated_as_read_only_explanation(self):
        before = self.client.session["itinerary_assistant_new"]["values"]
        transport, cfg = self.failed_transport(), config()
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            page = self.post(self.page, "你先说说为什么这么安排，预算改成75元。")
        self.assertIn("这次回复没能处理好", page.context["error"])
        self.assertEqual(self.client.session["itinerary_assistant_new"]["values"], before)
        self.assertEqual(len(transport.calls), 1)

    def test_invalid_required_field_rejects_entire_mixed_batch_without_success_receipt(self):
        for name, arguments in (("find_places", {}), ("find_places", {"query": "  "}), ("chat", {})):
            with self.subTest(tool=name, arguments=arguments):
                page = self.client.get(self.url)
                before = self.client.session["itinerary_assistant_new"]
                body = chat_body(None, finish_reason="tool_calls")
                body["choices"][0]["message"]["tool_calls"] = [
                    {"type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
                    for tool, args in (("update_plan", {"budget_yuan": "75", "reply": "预算已改成75元"}),
                                       (name, arguments))]
                cfg = config()
                transport = MockTransport([MockResponse(body=body)])
                with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                      patch("planning.ai_services.load_config", return_value=cfg)):
                    result = self.post(page, "查动物园门票，再把预算改成75元。")
                self.assertIn("这次回复没能处理好", result.context["error"])
                after = self.client.session["itinerary_assistant_new"]
                for field in ("values", "multiday", "chat_turns"):
                    self.assertEqual(after[field], before[field])
                self.assertNotContains(result, "预算已改成75元")
                self.assertEqual(len(transport.calls), 1)
                record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=page.context["form_key"])
                self.assertEqual(record.response_json["error"], "invalid_tool")

    def test_length_truncation_explains_saved_facts_once_with_diagnostics_and_actual_charge(self):
        for arguments in ('{"reply":"sk-replay-secret", "depart"', '{"budget_yuan":"75"}'):
            with self.subTest(arguments=arguments):
                self.replay_truncated_response(arguments, read_only=True)

    def test_length_truncation_never_applies_mixed_changes(self):
        self.replay_truncated_response('{"budget_yuan":"75", "depart"', read_only=False)

    def replay_truncated_response(self, arguments, *, read_only):
        page = self.client.get(self.url)
        before = self.client.session["itinerary_assistant_new"]
        body = chat_body(None, finish_reason="length")
        body["choices"][0]["message"]["tool_calls"] = [{"id": "truncated-replay", "type": "function",
            "function": {"name": "update_plan", "arguments": arguments}}]
        cfg = config()
        transport = MockTransport([MockResponse(body=body)])
        spent = AiBudget.current().spent_micros
        key = page.context["form_key"]
        message = "你先说说为什么这么安排。" if read_only else "解释一下安排，再把预算改成75元。"
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            result = self.post(page, message)
            self.client.post(self.url, {"action": "message", "request_key": key,
                "draft_version": page.context["draft_version"], "message": message}, follow=True)
        after = self.client.session["itinerary_assistant_new"]
        self.assertEqual(after["values"], before["values"])
        self.assertEqual(after["multiday"], before["multiday"])
        record = IdempotencyRecord.objects.get(scope="assistant-deepseek", key=key)
        if read_only:
            self.assertFalse(result.context.get("error"), result.context.get("error"))
            reply = result.context["chat_turns"][-1]["reply"]
            for fact in ("08:00", "20:30", "40.00", "生成后"):
                self.assertIn(fact, reply)
            failure = record.response_json["recovered_from"]
        else:
            self.assertIn("这次回复没能处理好", result.context["error"])
            self.assertEqual(after["chat_turns"], before["chat_turns"])
            failure = record.response_json
        self.assertEqual(failure["error"], "invalid_tool")
        self.assertEqual(failure["diagnostic"]["finish_reason"], "length")
        self.assertIn("截断", failure["diagnostic"]["reason"])
        self.assertIn("truncated-replay", json.dumps(failure))
        self.assertNotIn("sk-replay-secret", json.dumps(failure))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiBudget.current().spent_micros - spent, 300)
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertEqual(AiLedger.objects.latest("pk").status, "settled")

    def test_query_cards_survive_refresh_as_query_time_facts(self):
        Place.objects.get(code="CS-REAL-10").versions.update(ticket_cents=6000)
        page = self.client.get(self.url)
        self.assertContains(page, "查到的景点")
        row = page.context["place_results"][0]
        self.assertEqual(row["ticket"], 4000)
        self.assertEqual(row["day"].isoformat(), "2026-11-21")
        self.assertEqual(row["source_date"], self.page.context["place_results"][0]["source_date"])
        self.assertContains(page, "40.00")

    def test_t19_latest_query_cards_clear_but_history_reaches_next_request(self):
        summary = self.page.context["chat_turns"][-1]["query_reply"]
        provider = Mock(return_value={"tool": "chat", "arguments": {"reply": "继续交流。"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(self.page, "谢谢")
        self.assertNotIn("query_results", self.client.session["itinerary_assistant_new"])
        self.assertNotContains(page, "查到的景点")
        self.assertIn(summary, json.dumps(page.context["chat_turns"], ensure_ascii=False))
        self.assertNotContains(self.client.get(self.url), "查到的景点")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            self.post(page, "继续")
        self.assertIn(summary, json.dumps(provider.call_args.kwargs["context"], ensure_ascii=False))

    def test_t19_trip_query_replaces_place_query_then_nonquery_clears_trip_cards(self):
        trip = Trip.objects.create(owner=self.user, name="查询行程", trip_date="2026-11-28")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "find_trips", "arguments": {}})):
            page = self.post(self.page, "找我的行程")
        self.assertNotContains(page, "查到的景点")
        self.assertEqual(self.client.session["itinerary_assistant_new"]["attachments"]["trip_ids"], [trip.pk])
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "chat", "arguments": {"reply": "好的。"}})):
            self.post(page, "谢谢")
        state = self.client.session["itinerary_assistant_new"]
        self.assertNotIn("trip_ids", state["attachments"])
        self.assertIn("找到1条行程", json.dumps(state["chat_turns"], ensure_ascii=False))

    def test_t19_successful_card_submit_clears_old_query_without_erasing_chat(self):
        before = self.client.session["itinerary_assistant_new"]["chat_turns"]
        page = self.client.post(self.url, {"action": "card_remove_place", "place_code": "CS-REAL-10",
            "request_key": self.page.context["form_key"], "draft_version": self.page.context["draft_version"]}, follow=True)
        self.assertFalse(page.context.get("error"), page.context.get("error"))
        self.assertNotContains(page, "查到的景点")
        self.assertEqual(self.client.session["itinerary_assistant_new"]["chat_turns"], before)

    def test_empty_new_query_replaces_old_cards_instead_of_showing_old_matches(self):
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={"tool": "find_places", "arguments": {
                "query": "不存在的测试景点"}})):
            page = self.post(self.page, "查不存在的测试景点")
        self.assertContains(page, "没有找到这个景点")
        self.assertNotContains(page, "查到的景点")
        self.assertNotContains(self.client.get(self.url), "查到的景点")


class ExecutionAssistantContextTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.adopted_started_trip(order="SYN-A,SYN-B", budget="100", rests=())
        response = self.report(self.trip, current="11:00", current_location_code="SYN-A", place_code="SYN-A",
                               arrive="10:00", visit_start="10:05", leave="11:00", result="completed", payment_yuan="5")
        self.assertEqual(response.status_code, 302)
        self.trip.refresh_from_db()
        self.url = reverse("planning:assistant_trip", args=[self.trip.pk])

    def adjustment_post(self, page, *, action="message", message="调整剩余行程", decision=None, **fields):
        provider = Mock(return_value=decision or {"tool": "adjust_remaining", "arguments": {
            "location_code": "SYN-A", "adjust_time": "11:00", "skip_codes": ["SYN-B"]}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            return self.client.post(self.url, {"action": action, "message": message,
                "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], **fields}, follow=True)

    def test_t19_adjust_topic_change_and_explicit_close_allow_adjusting_again(self):
        original_plan = self.trip.adopted_plan_id
        for close in (False, True):
            with self.subTest(explicit_close=close):
                page = self.adjustment_post(self.client.get(self.url))
                self.assertIn("adjustment", page.context)
                before = self.client.session[f"itinerary_assistant_{self.trip.pk}"]
                if close:
                    post = {"action": "close_adjust", "request_key": page.context["form_key"],
                            "draft_version": page.context["draft_version"]}
                    with patch("planning.assistant_tools.interpret") as model:
                        page = self.client.post(self.url, post, follow=True)
                        model.assert_not_called()
                    self.assertEqual(self.client.post(self.url, post).status_code, 302)
                    self.assertEqual(self.client.session[f"itinerary_assistant_{self.trip.pk}"]["chat_turns"], before["chat_turns"])
                else:
                    page = self.adjustment_post(page, message="先聊聊", decision={"tool": "chat", "arguments": {"reply": "随时可以继续调整。"}})
                self.assertFalse(page.context.get("error"), page.context.get("error"))
                self.assertNotIn("adjust", self.client.session[f"itinerary_assistant_{self.trip.pk}"])
                self.assertNotContains(page, "data-assistant-adjustment")
                self.assertNotContains(self.client.get(self.url), "data-assistant-adjustment")
                page = self.adjustment_post(page)
                self.assertEqual(page.context["adjustment"]["skip_codes"], ["SYN-B"])
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.adopted_plan_id, original_plan)
        self.assertEqual(self.trip.visits.count(), 1)
        self.assertEqual(self.trip.payments.get().amount_cents, 500)

    def test_t19_failed_turn_and_stale_or_invalid_close_preserve_adjustment(self):
        page = self.adjustment_post(self.client.get(self.url))
        before = self.client.session[f"itinerary_assistant_{self.trip.pk}"]
        failed = self.adjustment_post(page, decision={"tool": "adjust_remaining", "arguments": {"skip_codes": ["SYN-A"]}})
        self.assertIn("已完成", failed.context["error"])
        self.assertEqual(self.client.session[f"itinerary_assistant_{self.trip.pk}"], before)
        for fields in ({"request_key": "bad"}, {"draft_version": "bad"}, {"draft_version": "0"}):
            page = self.adjustment_post(page, action="close_adjust", **fields)
            self.assertTrue(page.context.get("error"))
            self.assertEqual(self.client.session[f"itinerary_assistant_{self.trip.pk}"], before)

    def test_t19_use_saved_failure_preserves_adjustment(self):
        page = self.adjustment_post(self.client.get(self.url))
        before = self.client.session[f"itinerary_assistant_{self.trip.pk}"]
        page = self.adjustment_post(page, action="use_saved")
        self.assertTrue(page.context.get("error"))
        self.assertEqual(self.client.session[f"itinerary_assistant_{self.trip.pk}"], before)

    def test_t13_cross_second_retry_after_model_success_before_session_commit(self):
        from datetime import datetime, timedelta
        from django.utils import timezone
        from .errors import InvalidInput
        from .test_assistant_request_budget import response_for

        cfg = config()
        transport = MockTransport([response_for([("adjust_remaining", {
            "location_code": "SYN-A", "adjust_time": "11:00", "skip_codes": ["SYN-B"]})])])
        instant = timezone.make_aware(datetime.combine(self.trip.trip_date, datetime.min.time()).replace(hour=11))
        page = self.client.get(self.url)
        post = {"action": "message", "request_key": page.context["form_key"],
                "draft_version": page.context["draft_version"], "message": "跳过SYN-B，调整剩余路线"}
        with (self.settings(ITINERARY_ASSISTANT_PROVIDER="planning.assistant_deepseek.interpret"),
              patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            with (patch("planning.assistant_tools.timezone.localtime", return_value=instant),
                  patch("planning.assistant_views._success", side_effect=InvalidInput("注入Session提交前失败"))):
                failed = self.client.post(self.url, post)
            self.assertEqual(failed.status_code, 302)
            failed = self.client.get(failed.url)
            self.assertIn("注入Session提交前失败", failed.context["error"])
            self.assertNotIn(f"itinerary_assistant_{self.trip.pk}", self.client.session)
            spent = AiBudget.current().spent_micros
            self.assertGreater(spent, 0)
            with patch("planning.assistant_tools.timezone.localtime", return_value=instant + timedelta(seconds=2)):
                page = self.client.post(self.url, post, follow=True)
            self.assertFalse(page.context.get("error"), page.context.get("error"))
            self.assertEqual(page.context["adjustment"]["skip_codes"], ["SYN-B"])
            self.assertEqual(self.client.post(self.url, post).status_code, 302)
        self.assertEqual(len(transport.calls), 1)
        frame = json.loads(transport.calls[0]["payload"]["messages"][0]["content"].split("当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["execution"]["server_time"], "11:00:00")
        self.assertEqual(AiBudget.current().spent_micros, spent)
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertEqual(AiLedger.objects.count(), 1)
        self.assertEqual(IdempotencyRecord.objects.filter(scope="assistant-deepseek").count(), 1)
        self.assertEqual(self.trip.visits.count(), 1)
        self.assertEqual(self.trip.payments.get().amount_cents, 500)

    def test_execution_facts_reach_provider_and_remaining_adjustment_can_be_adopted(self):
        captured = {}
        def provider(**kwargs):
            captured.update(kwargs["context"])
            return {"tool": "adjust_remaining", "arguments": {
                "location_code": "SYN-A", "adjust_time": "11:00", "skip_codes": ["SYN-B"]}}
        page = self.client.get(self.url)
        original_plan = self.trip.adopted_plan_id
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.post(self.url, {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
                "message": "SYN-B不去了，我已离开SYN-A，请调整剩余路线"}, follow=True)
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
            page = self.client.post(self.url, {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
                "message": "这里不去了"}, follow=True)
        self.assertContains(page, "已完成")
        self.assertEqual(pending_order(self.trip), ["SYN-B"])
        self.assertEqual(self.trip.visits.count(), 1)
