"""A real-sized catalog and continuous session must fit the existing input budget."""
import json
from uuid import uuid4
from unittest.mock import patch

from django.test import TestCase, SimpleTestCase
from django.urls import reverse

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from . import assistant_deepseek, assistant_tools
from .models import CandidateEntry, AiBudget, AiLedger, IdempotencyRecord
from .test_ai_adapter import chat_body, config
from .test_realdata_business_v8 import ORIGIN, V8ImportedCatalogMixin
from .testutils import assistant_draft_for
from . import test_assistant as support
from .assistant_request import build_request, compact_tool_definitions


def response_for(calls):
    body = chat_body(None, finish_reason="tool_calls")
    body["choices"][0]["message"]["tool_calls"] = [{"id":f"budget-{index}","type":"function",
        "function":{"name":name,"arguments":json.dumps(arguments)}} for index,(name,arguments) in enumerate(calls)]
    return MockResponse(body=body)


class RequestContractTests(SimpleTestCase):
    def test_optional_interests_do_not_remove_hard_condition_confirmation(self):
        state={"uncertain_fields":["interest_tags","budget_yuan","return_date","reservation_codes"]}
        self.assertEqual(assistant_tools.blocking_fields(state),["budget_yuan","return_date","reservation_codes"])
        self.assertEqual(assistant_tools.pending_labels(state),["单人门票预算","返程日期","预约情况"])
        self.assertIn("interest_tags",state["uncertain_fields"])

    def test_compaction_preserves_every_tool_field_type_enum_and_required_contract(self):
        original=json.loads(json.dumps(assistant_deepseek.TOOLS))
        compact=compact_tool_definitions(assistant_deepseek.TOOLS)
        def contract(value):
            if isinstance(value,dict):
                return {key:contract(item) for key,item in value.items() if key!="description"}
            return [contract(item) for item in value] if isinstance(value,list) else value
        self.assertEqual(contract(compact),contract(original))
        self.assertEqual(assistant_deepseek.TOOLS,original)
        self.assertLess(len(json.dumps(compact,ensure_ascii=False)),len(json.dumps(original,ensure_ascii=False)))

    def test_latest_clarification_survives_history_reduction(self):
        context={"conditions":{"origin_code":ORIGIN},"pending_fields":["lodging_code"],
            "conversation":[{"role":"user","content":"说明当前安排"},
                {"role":"assistant","content":"很长的说明。"*4000+"\n还需要住宿附近的地点。"}]}
        packet=build_request(instructions=assistant_deepseek.INSTRUCTIONS,context=context,message="在五一广场附近",
            config=config(),tools=assistant_deepseek.TOOLS)
        self.assertGreater(packet.history_messages_removed,0)
        self.assertTrue(any("住宿附近的地点" in item["content"] for item in packet.messages if item["role"]=="assistant"))
        self.assertEqual(packet.messages[-1]["content"],"在五一广场附近")
        self.assertLessEqual(packet.input_bytes,24000)

    def test_escaped_long_conversation_never_exceeds_24000_serialized_http_bytes(self):
        noisy_turn = '她说："\\路径\\换\n行\\"' * 600
        context = {
            "conditions": {"origin_code": ORIGIN},
            "pending_fields": ["lodging_code"],
            "conversation": [
                {"role": "user", "content": noisy_turn},
                {"role": "assistant", "content": noisy_turn + "\n还需要住宿附近的地点。"},
            ],
        }
        cfg = config()
        packet = build_request(
            instructions=assistant_deepseek.INSTRUCTIONS,
            context=context,
            message='补充说明："\\带引号和换行\n' * 150,
            config=cfg,
            tools=assistant_deepseek.TOOLS,
        )
        transport = MockTransport([response_for([("chat", {"reply": "收到"})])])
        client = DeepSeekClient(cfg, transport)
        result = client.chat_messages(messages=packet.messages, tools=packet.tools, tool_choice="required")
        self.assertTrue(result.ok, result.error_message)
        wire_bytes = len(json.dumps(transport.calls[0]["payload"], ensure_ascii=False).encode("utf-8"))
        self.assertEqual(packet.input_bytes, wire_bytes)
        self.assertLessEqual(wire_bytes, 24000)

    def test_priority_pruning_preserves_rest_conditions_clarification_and_structured_query_evidence(self):
        extra_places = [
            {
                "code": f"EXTRA-{i:03d}",
                "name": f"非候选备用景点名称{i:03d}",
                "tags": ["自然风光", "亲子", "人文古迹", "城市漫步"],
                "ticket_cents": 5000,
                "reservation": "not_required",
            }
            for i in range(250)
        ]
        candidate_places = [
            {"code": "CS-REAL-10", "name": "长沙生态动物园", "tags": ["亲子"], "ticket_cents": 4000, "reservation": "not_required"},
            {"code": "CS-REAL-32", "name": "湖南烈士公园", "tags": ["休闲"], "ticket_cents": 0, "reservation": "not_required"},
        ]
        query_evidence = [{
            "code": "CS-REAL-10",
            "name": "长沙生态动物园",
            "day": "2026-11-21",
            "hours": "09:00–17:30",
            "ticket_cents": 4000,
            "reservation": "无需预约",
        }]
        context = {
            "today": "2026-11-24",
            "conditions": {
                "trip_date": "2026-11-21",
                "origin_code": ORIGIN,
                "candidate_codes": ["CS-REAL-32"],
                "rest_intervals": [[43200, 45000, "午休"]],
                "rest_node_codes": [ORIGIN],
            },
            "pending_fields": ["lodging_code"],
            "recent_messages": ["之前查过一遍景点", "请说明路线安排"],
            "recent_query_result": [query_evidence[0], dict(query_evidence[0])],
            "conversation": [
                {"role": "user", "content": "查一下动物园"},
                {"role": "assistant", "content": "长沙生态动物园：成人门票 40.00 元。" * 200},
                {"role": "user", "content": "解释一下安排"},
                {"role": "assistant", "content": "很长的历史说明。" * 1500 + "\n还需要住宿附近的地点。"},
            ],
            "places": [*candidate_places, *extra_places],
        }
        cfg = config()
        packet = build_request(
            instructions=assistant_deepseek.INSTRUCTIONS,
            context=context,
            message='补充说明："\\带引号和换行\n' * 80,
            config=cfg,
            tools=assistant_deepseek.TOOLS,
        )
        self.assertLessEqual(packet.input_bytes, 24000)
        frame = json.loads(packet.messages[0]["content"].split("当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["conditions"]["rest_intervals"], [[43200, 45000, "午休"]])
        self.assertEqual(frame["conditions"]["rest_node_codes"], [ORIGIN])
        self.assertEqual(frame["pending_fields"], ["lodging_code"])
        self.assertIn("住宿附近的地点", frame.get("clarification_target", ""))
        self.assertEqual(frame["recent_query_result"], query_evidence)
        kept_codes = {item["code"] for item in frame["places"]}
        self.assertTrue({"CS-REAL-10", "CS-REAL-32"} <= kept_codes)
        self.assertLess(len(frame["places"]), len(context["places"]))


class AssistantRequestBudgetTests(V8ImportedCatalogMixin, TestCase):
    send_model = support.DeepSeekAssistantTests.send_model
    def test_same_draft_continues_after_queries_and_long_explanation(self):
        from catalog.models import Place
        for code in ("CS-REAL-10","CS-REAL-32"):
            CandidateEntry.objects.create(owner=self.user,place=Place.objects.get(code=code))
        turns = [
            ("按我收藏的景点安排。",[("use_saved_places",{})]),
            ("11月21日到23日在长沙自驾，从五一广场出发，住在五一广场附近。第一天早上八点走，最后一天晚上九点前回来，单人门票预算100元。",
             [("explain_multiday_request",{"departure_date":"2026-11-21","return_date":"2026-11-23","origin_code":ORIGIN,
               "lodging_code":ORIGIN,"depart":"08:00","deadline":"21:00","budget_yuan":"100"})]),
            ("顺便查下动物园门票，再把最后返回改成八点半。",[("explain_multiday_request",{"deadline":"20:30"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"})]),
            ("顺便查下动物园门票，再把最后返回改成八点半。",[("explain_multiday_request",{"deadline":"20:30"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"})]),
            ("你先说说为什么这么安排。",[("chat",{"reply":"我来解释这次安排。"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"}),
               ("find_places",{"query":"CS-REAL-32","trip_date":"2026-11-21"})]),
            ("预算两个人一共300，包括酒店和油费。",[("explain_multiday_request",{"budget_yuan":"300"})]),
            ("酒店和油费不用管，单人门票预算150元。",[("explain_multiday_request",{"budget_yuan":"150"})]),
            ("长沙生态动物园必须去，烈士公园看时间安排。",[("plan_trip",{"must_visit_codes":["CS-REAL-10"]})]),
            ("能继续吗",[("chat",{"reply":"可以继续，条件已保留。","uncertain_fields":["interest_tags"]})]),
        ]
        cfg = config()
        self.assertEqual(cfg.max_input_bytes,24000)
        transport = MockTransport([response_for(calls) for _,calls in turns])
        with (patch("planning.ai_services.build_client",return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config",return_value=cfg)):
            page=self.client.get(reverse("planning:assistant"))
            for index,(message,_) in enumerate(turns):
                page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],"message":message})
                self.assertEqual(page.status_code,200)
                self.assertFalse(page.context.get("error"),f"turn {index}: {page.context.get('error')}")
                if index==5:
                    self.assertEqual(page.context["values"]["budget_yuan"],"100")
                    self.assertIn("budget_yuan",assistant_draft_for(self.client).state["uncertain_fields"])
            self.assertEqual(len(transport.calls),len(turns))
            self.assertTrue(page.context["can_generate"],"Optional interests must not block the complete conversation")
            state=assistant_draft_for(self.client).state
            generated=self.client.post(reverse("planning:assistant"),{"action":"generate","request_key": page.context["request_keys"]["generate"], "draft_version": page.context["draft_version"]})
            self.assertEqual(generated.status_code,302)
            plan=self.client.get(generated.url).context["plan"]
            self.assertTrue(all(day["result"]["formally_passed"] for day in plan.days))
            adopted=self.client.post(reverse("planning:multiday_adopt",args=[plan.pk]),{"request_key":uuid4().hex})
            self.assertIn(adopted.status_code,(200,302))
            plan.refresh_from_db()
            self.assertIsNotNone(plan.adopted_at)
            self.assertEqual(plan.daily_trips.count(),3)
        self.assertEqual(state["values"]["budget_yuan"],"150")
        self.assertEqual(state["values"]["must_visit_codes"],["CS-REAL-10"])
        self.assertEqual(state["multiday"]["departure_date"],"2026-11-21")
        self.assertEqual(state["multiday"]["return_date"],"2026-11-23")
        for call,(message,_) in zip(transport.calls,turns):
            payload=call["payload"]
            self.assertEqual(payload["messages"][-1]["content"],message)
            wire_bytes=len(json.dumps(payload,ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(wire_bytes,cfg.max_input_bytes)
        metrics=IdempotencyRecord.objects.filter(scope="assistant-metrics")
        self.assertEqual(metrics.count(),len(turns))
        self.assertTrue(all(0 < row.response_json["input_bytes"] <= cfg.max_input_bytes for row in metrics))

    def test_short_followup_with_large_history_keeps_all_structured_conditions(self):
        catalog=assistant_tools.catalog_for(None)
        for place in catalog["attractions"]:
            place.version=place.latest_version()
        captured={}
        def capture(**kwargs):
            captured.update(kwargs["context"])
            return {"tool":"chat","arguments":{"reply":"好的"}}
        values={"trip_date":"2026-11-21","origin_code":ORIGIN,"depart":"08:00:00","deadline":"20:30:00",
                "budget_yuan":"150","candidate_codes":["CS-REAL-10","CS-REAL-32"],"must_visit_codes":["CS-REAL-10"],
                "reservation_codes":[],"excluded_codes":["CS-REAL-26"]}
        dates={"departure_date":"2026-11-21","return_date":"2026-11-23","lodging_code":ORIGIN,
               "reservation_lines":["2026-11-22 CS-REAL-10"]}
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=capture):
            assistant_tools.interpret(user=self.user,trip=None,message="你好",values=values,catalog=catalog,request_key="capture-wire",
                multiday=dates,pending_fields=["reservation_codes"],chat_turns=[{"user":"你先说说为什么这么安排。",
                "reply":"解释内容。"*4000,"query_reply":"长沙生态动物园（2026-11-21）：成人门票40.00元。"}])
        cfg=config()
        transport=MockTransport([response_for([("chat",{"reply":"可以继续。"})])])
        decision=assistant_deepseek._call(DeepSeekClient(cfg,transport),message="你好",context=captured)
        self.assertEqual(decision.get("tool"),"chat",decision)
        self.assertEqual(len(transport.calls),1)
        payload=transport.calls[0]["payload"]
        frame=json.loads(payload["messages"][0]["content"].split("当前条件与可用资料\n",1)[1])
        self.assertEqual(frame["conditions"],captured["conditions"])
        self.assertEqual(frame["multiday"],captured["multiday"])
        self.assertEqual(frame["pending_fields"],captured["pending_fields"])
        self.assertEqual(len(frame["places"]),len(captured["places"]))
        self.assertIn("40.00",json.dumps(frame,ensure_ascii=False))
        full_message="请继续安排"*200  # The UI accepts 1000 characters; do not silently truncate them.
        self.assertEqual(len(full_message),1000)
        packet=build_request(instructions=assistant_deepseek.INSTRUCTIONS,context=captured,message=full_message,
            config=cfg,tools=assistant_deepseek.TOOLS)
        self.assertEqual(packet.messages[-1]["content"],full_message)
        self.assertLessEqual(packet.input_bytes,cfg.max_input_bytes)

    def test_explanation_uses_latest_query_once(self):
        from . import test_assistant as support
        page=support.DeepSeekAssistantTests.ready_draft(self)
        page=support.DeepSeekAssistantTests.send_model(self,page,"查一下动物园门票。",[("find_places",{"query":"CS-REAL-10"})])
        page=support.DeepSeekAssistantTests.send_model(self,page,"你先说说为什么这么安排。",[("chat",{"reply":"说明安排。"}),
            ("find_places",{"query":"CS-REAL-10"}),("find_places",{"query":"CS-REAL-32"})])
        reply=page.context["chat_turns"][-1]["reply"]
        self.assertEqual(reply.count("40.00"),1)

    def test_long_continuous_chat_keeps_draft_instead_of_requiring_reset(self):
        page=support.DeepSeekAssistantTests.ready_draft(self)
        expected=dict(page.context["values"])
        cfg=config()
        long_reply="当前条件和预约将继续保留。"*700
        transport=MockTransport([response_for([("chat",{"reply":long_reply})]) for _ in range(16)])
        with (patch("planning.ai_services.build_client",return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config",return_value=cfg)):
            for _ in range(16):
                page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],"message":"继续聊"})
                self.assertFalse(page.context.get("error"),page.context.get("error"))
                self.assertEqual(page.context["values"],expected)
        self.assertEqual(len(transport.calls),16)
        state=assistant_draft_for(self.client).state
        self.assertEqual(len(state["chat_turns"]),12)
        self.assertEqual(state["chat_turns"][-1]["reply"],long_reply)

    def test_impossible_capacity_is_not_sent_or_charged_and_preserves_draft(self):
        page=support.DeepSeekAssistantTests.ready_draft(self)
        expected=dict(page.context["values"])
        cfg=config(max_input_bytes=100)
        transport=MockTransport([response_for([("chat",{"reply":"unused"})])])
        before=AiBudget.current().spent_micros
        with (patch("planning.ai_services.build_client",return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config",return_value=cfg)):
            page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],"message":"你好"})
        self.assertEqual(page.context["values"],expected)
        self.assertContains(page,"出游条件已保留")
        self.assertNotIn("请缩短",page.context["error"])
        self.assertEqual(transport.calls,[])
        self.assertEqual(AiBudget.current().spent_micros,before)
        self.assertEqual(AiBudget.current().reserved_micros,0)
        self.assertEqual(AiLedger.objects.latest("pk").status,"void")

    def test_followup_after_query_and_long_history_keeps_rest_and_query_evidence(self):
        page = support.DeepSeekAssistantTests.ready_draft(self)
        draft = assistant_draft_for(self.client)
        draft.state["values"]["rest_intervals"] = [[43200, 45000, "午休"]]
        draft.state["values"]["rest_node_codes"] = [ORIGIN]
        draft.save(update_fields=["state"])
        page = self.client.get(reverse("planning:assistant"))
        page = support.DeepSeekAssistantTests.send_model(
            self, page, "查一下湖南省博物馆11月21日开放时间和预约要求。",
            [("find_places", {"query": "CS-REAL-04", "trip_date": "2026-11-21"})],
        )
        page = support.DeepSeekAssistantTests.send_model(
            self, page, "再解释一下。",
            [("chat", {"reply": "很长的说明。" * 3500 + "\n还需要住宿附近的地点。"})],
        )
        captured = {}
        cfg = config()
        transport = MockTransport([response_for([("chat", {"reply": "博物馆需预约。"})])])

        def inspect_and_forward(**kwargs):
            captured.update(kwargs["context"])
            return assistant_deepseek._call(DeepSeekClient(cfg, transport), message=kwargs["message"], context=kwargs["context"])

        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg),
              self.settings(ITINERARY_ASSISTANT_PROVIDER=inspect_and_forward)):
            page = self.client.post(reverse("planning:assistant"), {
                "action": "message",
                "request_key": page.context["request_keys"]["message"],
                "draft_version": page.context["draft_version"],
                "message": "刚才说哪天关门、要不要预约？",
            })
        self.assertFalse(page.context.get("error"), page.context.get("error"))
        self.assertEqual(captured["conditions"]["rest_intervals"], [[43200, 45000, "午休"]])
        self.assertEqual(captured["conditions"]["rest_node_codes"], [ORIGIN])
        wire_payload = transport.calls[0]["payload"]
        wire_bytes = len(json.dumps(wire_payload, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(wire_bytes, 24000)
        frame = json.loads(wire_payload["messages"][0]["content"].split("当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["conditions"]["rest_intervals"], [[43200, 45000, "午休"]])
        self.assertEqual(frame["conditions"]["rest_node_codes"], [ORIGIN])
        evidence = frame["recent_query_result"]
        self.assertIsInstance(evidence, list)
        self.assertEqual(evidence[0]["code"], "CS-REAL-04")
        self.assertEqual(evidence[0]["day"], "2026-11-21")
        self.assertTrue(evidence[0]["hours"])
        self.assertEqual(evidence[0]["reservation"], "需要预约")
