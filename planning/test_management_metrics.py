from datetime import date, time
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from catalog.models import Place
from . import assistant_deepseek, management_metrics, multiday, stats_services
from .assistant_deepseek import AiInFlight
from .errors import InvalidInput
from .models import AiBudget, AiLedger, GenerationRequest, IdempotencyRecord
from .test_ai_adapter import chat_body, config
from .test_realdata_business import ORIGIN, V8ImportedCatalogMixin


class MultiDayManagementTests(V8ImportedCatalogMixin, TestCase):
    def generate(self, key="management-cross-day", *, empty=False):
        origin = Place.objects.get(code=ORIGIN)
        candidates = [] if empty else [Place.objects.get(code="CS-REAL-32")]
        return multiday.generate(user=self.user, origin=origin, lodging=origin, candidates=candidates,
            request_key=key, spec={
                "name": "PRIVATE_ROUTE_NAME", "start_date": date(2026, 11, 14), "end_date": date(2026, 11, 16),
                "depart": time(7), "deadline": time(22), "daily_depart": time(9), "daily_deadline": time(18),
                "budget_cents": 10000, "required": [], "interest_tags": [], "reservations": {},
            })

    def test_generation_replay_and_adoption_are_counted_once(self):
        before = GenerationRequest.objects.count()
        plan = self.generate()
        self.assertEqual(self.generate().pk, plan.pk)
        summary = management_metrics.multiday_summary()
        self.assertEqual((summary["total"], summary["passed"], summary["pass_rate"]), (1, 1, 1.0))
        self.assertEqual(summary["rows"][0]["active_days"], 1)
        self.assertIsNotNone(summary["duration_ms"])
        for _ in range(2):
            multiday.adopt(user=self.user, plan=plan)
        self.assertEqual(plan.daily_trips.count(), 3)
        summary = management_metrics.multiday_summary()
        self.assertEqual((summary["adopted"], summary["saved_plans"], summary["saved_adopted"]), (1, 1, 1))
        self.assertEqual(GenerationRequest.objects.count(), before)
        self.assertEqual(stats_services.summarise(stats_services.filter_requests())["total"], before)

    def test_failures_are_recorded_and_editing_a_failed_submission_still_works(self):
        for _ in range(2):
            with self.assertRaises(InvalidInput):
                self.generate(empty=True)
        failed = management_metrics.multiday_summary()
        self.assertEqual((failed["total"], failed["failed"], failed["pass_rate"]), (1, 1, 0))
        self.assertIn("至少选择", failed["rows"][0]["message"])
        self.generate()
        summary = management_metrics.multiday_summary()
        self.assertEqual((summary["total"], summary["passed"], summary["failed"]), (2, 1, 1))

    def test_delayed_failure_cannot_replace_success(self):
        self.generate()
        row = IdempotencyRecord.objects.get(scope=management_metrics.MULTIDAY_SCOPE)
        management_metrics.finish_multiday(row, {}, duration_ms=1, error=InvalidInput("late duplicate"))
        self.assertEqual(management_metrics.multiday_summary()["passed"], 1)

    def test_legacy_saved_plans_are_not_fabricated_generation_successes(self):
        self.generate()
        IdempotencyRecord.objects.filter(scope=management_metrics.MULTIDAY_SCOPE).delete()
        summary = management_metrics.multiday_summary()
        self.assertEqual((summary["total"], summary["saved_plans"]), (0, 1))
        self.assertIsNone(summary["pass_rate"])

    def test_staff_views_are_filtered_and_do_not_expose_route_contents(self):
        self.generate()
        url = reverse("planning:stats_dashboard")
        self.assertIn(self.client.get(url, {"section": "multiday"}).status_code, (302, 403))
        self.client.force_login(self.admin_user)
        response = self.client.get(url, {"section": "multiday"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["metrics"]["total"], 1)
        self.assertNotContains(response, "PRIVATE_ROUTE_NAME")
        self.assertContains(response, "跨日规划")
        filtered = self.client.get(url, {"section": "multiday", "date_from": "2099-01-01"})
        self.assertEqual(filtered.context["metrics"]["total"], 0)


class AssistantManagementTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("metrics-chat", password=None)

    def invoke(self, *, name="chat", arguments=None, key="metrics-chat-1"):
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [{
            "id": "metrics-tool", "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments or {"reply": "PRIVATE_CHAT_DO_NOT_RENDER"}),
            },
        }]
        self.transport = MockTransport([MockResponse(body=body)])
        client = DeepSeekClient(config(), self.transport)
        with patch("planning.ai_services.build_client", return_value=client):
            return assistant_deepseek.interpret(message="谢谢", context={}, user=self.user, trip_id=None, request_key=key)

    def test_replayed_chat_does_not_add_requests_calls_or_cost(self):
        self.invoke()
        first = management_metrics.assistant_summary()
        self.invoke()
        summary = management_metrics.assistant_summary()
        self.assertEqual((summary["total"], summary["passed"], summary["failed"], summary["calls"]), (1, 1, 0, 1))
        self.assertEqual(summary["known_micros"], first["known_micros"])
        self.assertGreater(summary["known_micros"], 0)
        self.assertIsNotNone(summary["duration_ms"])
        self.assertEqual(GenerationRequest.objects.count(), 0)

    def test_t19_settlement_cas_conflict_records_metrics_before_raising_original(self):
        real_phase = assistant_deepseek._phase
        original = AiInFlight("original CAS conflict")

        def conflict(record, phase, **detail):
            if phase == "settled":
                raise original
            return real_phase(record, phase, **detail)

        with patch("planning.assistant_deepseek._phase", side_effect=conflict) as phase:
            with self.assertRaises(AiInFlight) as caught:
                self.invoke(key="t19-cas")
        self.assertIs(caught.exception, original)
        self.assertEqual(sum(call.args[1] == "settled" for call in phase.call_args_list), 1)
        summary = management_metrics.assistant_summary()
        self.assertEqual((summary["total"], summary["calls"]), (1, 1))
        metric = IdempotencyRecord.objects.get(scope="assistant-metrics")
        self.assertEqual(metric.response_json["error"], "system_error")
        self.assertIsNotNone(metric.response_json["duration_ms"])
        self.assertGreater(summary["known_micros"], 0)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(AiBudget.current().reserved_micros, 0)

    def test_t19_fallback_cas_keeps_original_error_and_records_metrics(self):
        real_phase = assistant_deepseek._phase
        original = RuntimeError("original failure")

        def conflict(record, phase, **detail):
            if phase == "settled":
                raise AiInFlight("fallback CAS conflict")
            if phase == "dispatched":
                raise original
            return real_phase(record, phase, **detail)

        with patch("planning.assistant_deepseek._phase", side_effect=conflict):
            with self.assertRaises(RuntimeError) as caught:
                self.invoke(key="t19-fallback-cas")
        self.assertIs(caught.exception, original)
        summary = management_metrics.assistant_summary()
        self.assertEqual(summary["total"], 1)
        metric = IdempotencyRecord.objects.get(scope="assistant-metrics")
        self.assertEqual(metric.response_json["error"], "system_error")
        self.assertIsNotNone(metric.response_json["duration_ms"])
        self.assertEqual(len(self.transport.calls), 0)
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertEqual(AiLedger.objects.get().status, "void")

    def test_invalid_reply_is_a_failed_request_with_its_real_cost(self):
        with self.assertRaises(InvalidInput):
            self.invoke(name="not-a-tool")
        summary = management_metrics.assistant_summary()
        self.assertEqual((summary["failed"], summary["calls"]), (1, 1))
        self.assertEqual(summary["rows"][0]["label"], "回复格式无效")
        self.assertGreater(summary["known_micros"], 0)

    def test_unknown_settlement_is_not_zero_cost_and_void_is_separate(self):
        AiLedger.objects.create(call_uid="unknown-metrics", stage="assistant-tools", status="settled",
                                reserved_micros=1000, settled_micros=1000, cost_basis="reserved")
        AiLedger.objects.create(call_uid="void-metrics", stage="assistant-tools", status="void",
                                reserved_micros=2000, settled_micros=0, cost_basis="reserved")
        summary = management_metrics.assistant_summary()
        self.assertEqual((summary["known_micros"], summary["unknown_calls"], summary["reserved_micros"], summary["released"]),
                         (0, 1, 1000, 1))

    def test_budget_refusal_is_visible_without_a_network_call(self):
        AiBudget.objects.filter(pk=AiBudget.current().pk).update(budget_micros=1)
        from aiadapter.errors import BudgetExhausted
        with self.assertRaises(BudgetExhausted):
            self.invoke()
        summary = management_metrics.assistant_summary()
        self.assertEqual((summary["total"], summary["failed"], summary["calls"]), (1, 1, 0))
        self.assertEqual(summary["rows"][0]["label"], "预算不足")
        self.assertEqual(len(self.transport.calls), 0)

    def test_staff_assistant_summary_does_not_render_chat_or_keys(self):
        self.invoke()
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        response = self.client.get(reverse("planning:stats_dashboard"), {"section": "assistant"})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "PRIVATE_CHAT_DO_NOT_RENDER")
        self.assertNotContains(response, "sk-test-not-a-real-key")
        self.assertContains(response, "AI 助手")
        self.assertEqual(response.context["summary"]["total"], 0)
        filtered = management_metrics.assistant_summary(date_from="2099-01-01")
        self.assertEqual((filtered["total"], filtered["calls"]), (0, 0))


class ManagementPaginationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("metrics-pages", is_staff=True)
        self.client.force_login(self.user)
        for scope in (management_metrics.MULTIDAY_SCOPE, "assistant-deepseek"):
            IdempotencyRecord.objects.bulk_create([
                IdempotencyRecord(owner=self.user, scope=scope, key=f"page-{i}", payload_hash="fixture",
                    response_json=({"status": "input_error", "error_code": "INVALID_INPUT"} if i % 3 == 0 else {"status": "passed"})
                        if scope == management_metrics.MULTIDAY_SCOPE else
                        ({"error": "budget", "private": "PRIVATE_PAGINATION_CHAT"} if i % 3 == 0 else {"tool": "chat"}))
                for i in range(63)
            ])

    def test_all_records_reachable_without_overlap_for_both_sections(self):
        for summary in (management_metrics.multiday_summary, management_metrics.assistant_summary):
            first, second = summary(), summary(page=2)
            self.assertEqual((len(first["rows"]), len(second["rows"])), (50, 13))
            self.assertFalse({r["id"] for r in first["rows"]} & {r["id"] for r in second["rows"]})
            self.assertEqual(second["total"], 63)
            self.assertEqual(summary(page="not-a-page")["page"].number, 1)
            self.assertEqual(summary(page="9999")["page"].number, 2)

    def test_failure_filters_do_not_change_overview_or_fee_denominators(self):
        AiLedger.objects.create(call_uid="paging-cost", stage="assistant-tools", status="settled",
                                reserved_micros=100, settled_micros=20, cost_basis="estimate")
        for summary in (management_metrics.multiday_summary, management_metrics.assistant_summary):
            all_rows = summary()
            filtered = summary(status="failed")
            self.assertEqual(filtered["record_total"], 21)
            self.assertEqual((filtered["total"], filtered["passed"], filtered["failed"]), (63, 42, 21))
            self.assertEqual(filtered.get("known_micros"), all_rows.get("known_micros"))
        self.assertEqual(management_metrics.assistant_summary(error="budget")["record_total"], 21)
        self.assertEqual(management_metrics.multiday_summary(error="INVALID_INPUT")["record_total"], 21)
        self.assertEqual(management_metrics.multiday_summary(status="processing")["record_total"], 0)

    def test_links_preserve_date_filters_but_switching_section_resets_record_filters(self):
        response = self.client.get(reverse("planning:stats_dashboard"), {
            "section": "assistant", "date_from": "2020-01-01", "metric_status": "passed"})
        self.assertIn("metric_status=passed", response.context["metrics"]["page_query"])
        unfiltered = self.client.get(reverse("planning:stats_dashboard"), {"section": "assistant", "date_from": "2020-01-01"})
        self.assertContains(unfiltered, "metrics_page=2")
        self.assertNotContains(response, "PRIVATE_PAGINATION_CHAT")
        self.assertEqual(response.context["metrics"]["record_total"], 42)
        multiday_link = next(x["url"] for x in response.context["section_links"] if "section=multiday" in x["url"])
        self.assertIn("date_from=2020-01-01", multiday_link)
        self.assertNotIn("metric_status", multiday_link)
        empty = self.client.get(reverse("planning:stats_dashboard"), {"section": "assistant", "date_from": "2099-01-01", "metrics_page": 2})
        self.assertContains(empty, "没有符合筛选条件的助手请求")
