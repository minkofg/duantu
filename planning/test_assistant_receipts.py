"""Independent QA regressions: visible receipts, query memory and effective times."""
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.conf import settings
from django.urls import reverse

from . import test_assistant as support
from .assistant_turn import normalize_decision
from .test_realdata_business_v8 import ORIGIN, TEST_PASSWORD, V8ImportedCatalogMixin
from .testutils import assistant_draft_for


class BudgetReceiptTests(SimpleTestCase):
    def test_unconfirmed_total_does_not_claim_a_per_person_conversion(self):
        result = normalize_decision({"tool": "plan_trip", "arguments": {"budget_yuan": "300"}},
            message="预算两个人一共300，包括酒店和油费。", context={"today": "2026-11-14"})
        arguments = result["arguments"]
        self.assertNotIn("budget_yuan", arguments)
        self.assertIn("budget_yuan", arguments["uncertain_fields"])
        self.assertNotIn("折算", " ".join(arguments.get("_notices", [])))

    def test_exposed_default_time_is_not_an_extra_user_correction_target(self):
        result = normalize_decision({"tool": "explain_multiday_request", "arguments": {"reply": "首日改8点"}},
            message="不是九点，是八点，其他照旧。", context={"today": "2026-11-14",
                "conditions": {"depart": "09:00:00", "deadline": "22:00:00"},
                "multiday": {"daily_depart": "09:00:00", "daily_deadline": "18:00:00"},
                "default_fields": ["daily_depart", "daily_deadline"]})
        self.assertEqual(result["arguments"].get("depart"), "08:00:00")
        self.assertNotIn("daily_depart", result["arguments"])


class AssistantReceiptTests(V8ImportedCatalogMixin, TestCase):
    send_model = support.DeepSeekAssistantTests.send_model

    def draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "11月21日到23日从五一广场自驾，住五一广场附近，首日8点出发，最后一天晚上9点返回，单人门票预算100元，想去烈士公园。", [
                ("explain_multiday_request", {"departure_date": "2026-11-21", "return_date": "2026-11-23",
                 "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "08:00", "deadline": "21:00",
                 "budget_yuan": "100", "candidate_codes": ["CS-REAL-32"]})])

    def query_and_edit(self, page):
        return self.send_model(page, "顺便查下动物园门票，再把最后返回改成八点半。", [
            ("explain_multiday_request", {"deadline": "20:30"}),
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
        ])

    def test_mixed_query_receipt_survives_refresh_and_reaches_next_model_turn(self):
        page = self.query_and_edit(self.draft())
        self.assertEqual(page.context["values"]["deadline"], "20:30:00")
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("长沙生态动物园", reply)
        self.assertIn("40.00", reply)
        self.assertContains(page, 'id="assistant-place-title"')
        page = self.client.get(reverse("planning:assistant"))
        self.assertIn("40.00", page.context["chat_turns"][-1]["reply"])

        def provider(**kwargs):
            text = json.dumps(kwargs["context"]["conversation"], ensure_ascii=False)
            self.assertIn("长沙生态动物园", text)
            self.assertIn("40.00", text)
            return {"tool": "chat", "arguments": {"reply": "查询结果已经保留。"}}
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.post(reverse("planning:assistant"), {"action": "message",
                "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"], "message": "你刚才查到了什么？"})
        self.assertFalse(page.context.get("error"))

    def test_unchanged_request_has_its_own_visible_reply(self):
        page = self.query_and_edit(self.draft())
        page = self.query_and_edit(page)
        self.assertEqual(page.content.decode().count('class="assistant-bubble-reply"'), len(page.context["chat_turns"]))
        self.assertIn("40.00", page.context["chat_turns"][-1]["reply"])

    def test_provider_sees_effective_daily_defaults_without_saving_them_as_user_input(self):
        page = self.draft()
        def provider(**kwargs):
            dates = kwargs["context"]["multiday"]
            self.assertIn(dates.get("daily_depart"), ("09:00", "09:00:00"))
            self.assertIn(dates.get("daily_deadline"), ("18:00", "18:00:00"))
            self.assertIn("daily_depart", kwargs["context"].get("default_fields", []))
            return {"tool": "chat", "arguments": {"reply": "我会按实际条件说明。"}}
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            self.client.post(reverse("planning:assistant"), {"action": "message",
                "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"], "message": "你先说说为什么这么安排。"})
        state = assistant_draft_for(self.client).state
        self.assertNotIn("daily_depart", state["multiday"])

    def test_explanation_distinguishes_first_departure_from_daily_defaults(self):
        page = self.draft()
        page = self.send_model(page, "你先说说为什么这么安排。", [("chat", {
            "reply": "每天8点出发，其他安排已经优化好了。"})])
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertNotIn("每天8点", reply)
        self.assertIn("08:00", reply)
        self.assertIn("09:00", reply)
        self.assertIn("18:00", reply)
        self.assertIn("默认", reply)


class AssistantReceiptBrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    def test_mixed_queries_explanations_and_budget_receipts_are_visible(self):
        from aiadapter import DeepSeekClient, MockResponse, MockTransport
        from .test_ai_adapter import chat_body, config

        planning = ("explain_multiday_request", {"departure_date":"2026-11-21","return_date":"2026-11-23",
            "origin_code":ORIGIN,"lodging_code":ORIGIN,"depart":"08:00","deadline":"21:00",
            "budget_yuan":"100","candidate_codes":["CS-REAL-32"]})
        mixed = [("explain_multiday_request", {"deadline":"20:30"}),
                 ("find_places", {"query":"CS-REAL-10","trip_date":"2026-11-21"})]
        turns = [[planning], mixed, mixed, [("chat", {"reply":"每天8点出发"})],
                 [("explain_multiday_request", {"budget_yuan":"300"})],
                 [("explain_multiday_request", {"budget_yuan":"150"})],
                 [("explain_multiday_request", {"budget_yuan":100})]]
        responses = []
        for calls in turns:
            body = chat_body(None, finish_reason="tool_calls")
            body["choices"][0]["message"]["tool_calls"] = [{"id":f"receipt-{i}", "type":"function",
                "function":{"name":name,"arguments":json.dumps(arguments)}} for i,(name,arguments) in enumerate(calls)]
            responses.append(MockResponse(body=body))
        cfg = config()
        transport = MockTransport(responses)
        output = Path(os.environ.get("TRAVEL_TEST_ARTIFACTS", str(settings.BASE_DIR / ".local-run"))) / "assistant-receipts"
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node",str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url,self.user.username,TEST_PASSWORD,str(output)],
                capture_output=True,encoding="utf-8",timeout=120)
        self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        self.assertEqual(len(transport.calls),7)
