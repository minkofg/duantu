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
from .test_realdata_business import ORIGIN, V8ImportedCatalogMixin
from . import test_assistant as support
from .assistant_request import build_request, compact_tool_definitions


def response_for(calls):
    body = chat_body(None, finish_reason="tool_calls")
    body["choices"][0]["message"]["tool_calls"] = [{"id":f"budget-{index}","type":"function",
        "function":{"name":name,"arguments":json.dumps(arguments)}} for index,(name,arguments) in enumerate(calls)]
    return MockResponse(body=body)


class RequestContractTests(SimpleTestCase):
    def test_instructions_cover_black_box_misoperations_in_full_request(self):
        packet = build_request(instructions=assistant_deepseek.INSTRUCTIONS, context={}, message="你好",
                               config=config(), tools=assistant_deepseek.TOOLS)
        system = packet.messages[0]["content"]
        for clause in (
            "不在places目录", "严禁替换", "暂未收录/不可规划", "严禁声称已加入或设为必去",
            "lodging_code仅用户明确说明住宿地时填写", "未说明必须省略并追问", "严禁默认代填起点",
            "必须填depart与deadline", "不可仅填daily_depart/daily_deadline",
            "不支持预算不限", "不限/清空预算", "具体单人门票上限数字", "不要清空预算",
            "不能直接生成路线", "确认并生成路线", "严禁回复正在生成",
            "relax仅已有较多候选且需缩减时使用", "仅1个景点想轻松一点不传relax",
            "跨日用户说已预约某景点但未说明日期时", "必须将该景点编号写入confirm_reservations（仅编号）",
            "不要只放入uncertain_fields", "已预约 · 日期待确认",
            "调用update_plan时，不要在reply中复述日期、起点、预算、景点清单",
            "无额外问答或追问时reply留空串", "只作简短问答或追问",
            "提到的景点未收录时必须在reply明确告知暂未收录",
            "单人每天X元且已知天数按全程换算",
            "同一句话既问景点门票/开放时间等资料，又提出出游规划条件时",
            "必须在同一轮同时调用find_places和update_plan",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, system)
        self.assertLess(packet.input_bytes, 12000)

    def test_clearable_enum_arguments_pass_protocol_but_invalid_values_do_not(self):
        from .assistant_turn import VALID_ENUMS
        for field, values in VALID_ENUMS.items():
            for value in (*values, "illegal", " "):
                with self.subTest(field=field, value=value):
                    arguments = {field: value}
                    error = assistant_deepseek._argument_error(arguments, assistant_deepseek.TRIP_PROPERTIES)
                    self.assertEqual(bool(error), value not in values)
                    client = DeepSeekClient(config(), MockTransport([response_for([("update_plan", arguments)])]))
                    result = client.chat_messages(messages=[{"role": "user", "content": "修改条件"}],
                                                  tools=assistant_deepseek.TOOLS)
                    decision = assistant_deepseek._decision(result)
                    if value in values:
                        self.assertEqual(decision, {"tool": "update_plan", "arguments": arguments})
                    else:
                        self.assertEqual(decision.get("error"), "invalid_tool")

    def test_structured_question_for_whole_catalog_does_not_increase_request_baseline(self):
        question = {"slot": "reservations", "place_codes": [f"CS-REAL-{index:02d}" for index in range(1, 34)]}
        packet = build_request(instructions=assistant_deepseek.INSTRUCTIONS,
                               context={"pending_question": question}, message="你好",
                               config=config(), tools=assistant_deepseek.TOOLS)
        self.assertLessEqual(packet.input_bytes, 10608)  # #19, with no question/context at all.

    def test_tool_and_complete_request_bytes_decrease_from_issue_19_baseline(self):
        # d9d2531, adapter's unchanged UTF-8/json.dumps accounting; no history trimming.
        raw = len(json.dumps(assistant_deepseek.TOOLS, ensure_ascii=False).encode("utf-8"))
        compact = len(json.dumps(compact_tool_definitions(assistant_deepseek.TOOLS),
                                 ensure_ascii=False).encode("utf-8"))
        packet = build_request(instructions=assistant_deepseek.INSTRUCTIONS, context={}, message="你好",
                               config=config(), tools=assistant_deepseek.TOOLS)
        for actual, baseline in ((raw, 9638), (compact, 8020), (packet.input_bytes, 10608)):
            self.assertLessEqual(actual, baseline)
            self.assertLessEqual(actual, 24000)
        self.assertLess(raw, 10000)  # Retaining the routes must still save substantial schema bytes.
        self.assertEqual(packet.history_messages_removed, 0)
        print(f"T16 UTF-8 bytes: raw_tools={raw}, compact_tools={compact}, empty_hello={packet.input_bytes}")

    def test_required_tool_arguments_are_checked_before_dispatch(self):
        for name, field in (("find_places", "query"), ("chat", "reply")):
            for arguments in ({}, {field: ""}, {field: " \t\n"}, {field: None}, {field: []}):
                with self.subTest(tool=name, arguments=arguments):
                    client = DeepSeekClient(config(), MockTransport([response_for([(name, arguments)])]))
                    result = client.chat_messages(messages=[{"role": "user", "content": "查资料"}],
                                                  tools=assistant_deepseek.TOOLS)
                    decision = assistant_deepseek._decision(result)
                    self.assertEqual(decision.get("error"), "invalid_tool", decision)
                    self.assertIn(field, decision["diagnostic"]["reason"])

    def test_optional_interests_do_not_remove_hard_condition_confirmation(self):
        state={"uncertain_fields":["interest_tags","reservation_preference","budget_yuan","return_date","reservation_codes"]}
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
        context={"conditions":{"origin_code":ORIGIN},"pending_question":{"slot":"lodging_code","place_codes":[]},
            "conversation":[{"role":"user","content":"说明当前安排"},
                {"role":"assistant","content":"很长的说明。"*4000+"\n还需要住宿附近的地点。"}]}
        packet=build_request(instructions=assistant_deepseek.INSTRUCTIONS,context=context,message="在五一广场附近",
            config=config(),tools=assistant_deepseek.TOOLS)
        self.assertGreater(packet.history_messages_removed,0)
        frame=json.loads(packet.messages[0]["content"].split("当前条件与可用资料\n",1)[1])
        self.assertEqual(frame["pending_question"],context["pending_question"])
        self.assertFalse(any(item["role"]=="assistant" for item in packet.messages))
        self.assertEqual(packet.messages[-1]["content"],"在五一广场附近")
        self.assertLessEqual(packet.input_bytes,24000)


class AssistantRequestBudgetTests(V8ImportedCatalogMixin, TestCase):
    send_model = support.DeepSeekAssistantTests.send_model

    def test_t13_replay_ignores_only_execution_server_clock_and_keeps_real_changes_conflicting(self):
        from copy import deepcopy
        from .errors import IdempotencyConflict
        context = {"trip_status": "in_progress", "conditions": {"budget_yuan": "200"}, "execution": {
            "server_time": "11:00:00", "reported_time": "10:55", "reported_location_code": "A",
            "remaining_order": ["B"], "payments": [{"amount_cents": 500}]}}
        original = deepcopy(context)
        transport = MockTransport([response_for([("chat", {"reply": "已收到调整要求"})])])
        kwargs = dict(message="调整剩余路线", context=context, user=self.user, trip_id=123, request_key="t13-clock")
        with patch("planning.ai_services.build_client", return_value=DeepSeekClient(config(), transport)):
            first = assistant_deepseek.interpret(**kwargs)
            self.assertEqual(context, original)
            context["execution"]["server_time"] = "11:00:02"
            self.assertEqual(assistant_deepseek.interpret(**kwargs), first)
            for field, value in (("reported_time", "10:56"), ("reported_location_code", "B"),
                                 ("remaining_order", []), ("payments", [{"amount_cents": 600}])):
                changed = deepcopy(context)
                changed["execution"][field] = value
                with self.subTest(field=field), self.assertRaises(IdempotencyConflict):
                    assistant_deepseek.interpret(**{**kwargs, "context": changed})
            for changed in ({"message": "改成返回起点"}, {"trip_id": 124},
                            {"context": {**context, "conditions": {"budget_yuan": "300"}}}):
                with self.subTest(changed=changed), self.assertRaises(IdempotencyConflict):
                    assistant_deepseek.interpret(**{**kwargs, **changed})
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(AiLedger.objects.count(), 1)
        self.assertEqual(AiBudget.current().reserved_micros, 0)

    def test_t13_all_twelve_turns_reach_wire_and_oldest_pairs_trim_dynamically(self):
        page = support.DeepSeekAssistantTests.ready_draft(self)
        cfg = config()
        sizes = []
        for index in range(14):
            before = self.client.session["itinerary_assistant_new"]["chat_turns"]
            page = self.send_model(page, f"聊天第{index}轮", [("chat", {"reply": f"回答第{index}轮"})])
            payload = self.last_transport.calls[0]["payload"]
            expected = [item for turn in before[-12:] for item in (
                {"role": "user", "content": turn["user"]}, {"role": "assistant", "content": turn["reply"]})]
            self.assertEqual(payload["messages"][1:-1], expected)
            sizes.append(cfg.message_bytes(payload["messages"]) + len(json.dumps(payload["tools"], ensure_ascii=False).encode("utf-8")))
        session = self.client.session
        state = session["itinerary_assistant_new"]
        self.assertEqual(len(state["chat_turns"]), 12)
        # Recorded long replies are wire history only: persisted turns stay intact.
        state["chat_turns"][0]["reply"] = "最老的一轮" * 4000
        state["chat_turns"][1]["reply"] = "第二老的一轮" * 4000
        session["itinerary_assistant_new"] = state
        session.save()
        page = self.send_model(page, "继续保留近期记忆", [("chat", {"reply": "近期记忆已保留"})])
        payload = self.last_transport.calls[0]["payload"]
        expected = [item for turn in state["chat_turns"][2:] for item in (
            {"role": "user", "content": turn["user"]}, {"role": "assistant", "content": turn["reply"]})]
        self.assertEqual(payload["messages"][1:-1], expected)
        size = cfg.message_bytes(payload["messages"]) + len(json.dumps(payload["tools"], ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(size, 24000)
        metrics = IdempotencyRecord.objects.filter(scope="assistant-metrics").latest("pk").response_json
        self.assertEqual(metrics["history_messages_removed"], 4)
        self.assertIn("第二老的一轮", self.client.session["itinerary_assistant_new"]["chat_turns"][0]["reply"])
        print(f"T13 history wire bytes: short={min(sizes)}..{max(sizes)}, trimmed={size}, removed=4 messages")

    def test_exact_input_boundary_sends_once_or_releases_without_sending(self):
        from .errors import InvalidInput
        cfg = config()
        baseline = build_request(instructions=assistant_deepseek.INSTRUCTIONS, context={}, message="",
                                 config=cfg, tools=assistant_deepseek.TOOLS).input_bytes
        for size in (24000, 24001):
            transport = MockTransport([response_for([("chat", {"reply": "好的"})])])
            message = "x" * (size - baseline)
            before = AiBudget.current().spent_micros
            with patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)):
                kwargs = dict(message=message, context={}, user=self.user, trip_id=None, request_key=f"edge-{size}")
                if size == 24000:
                    packet = build_request(instructions=assistant_deepseek.INSTRUCTIONS, context={}, message=message,
                                           config=cfg, tools=assistant_deepseek.TOOLS)
                    self.assertEqual(packet.input_bytes, 24000)
                    first = assistant_deepseek.interpret(**kwargs)
                    self.assertEqual(assistant_deepseek.interpret(**kwargs), first)
                    self.assertEqual(len(transport.calls), 1)
                    payload = transport.calls[0]["payload"]
                    wire_size = cfg.message_bytes(payload["messages"]) + len(json.dumps(payload["tools"], ensure_ascii=False).encode("utf-8"))
                    self.assertEqual(wire_size, 24000)
                    print(f"T13 input boundary: actual wire={wire_size}, sends=1 (including replay)")
                else:
                    oversized = build_request(instructions=assistant_deepseek.INSTRUCTIONS, context={}, message=message,
                                              config=config(max_input_bytes=24001), tools=assistant_deepseek.TOOLS)
                    self.assertEqual(oversized.input_bytes, 24001)
                    with self.assertRaises(InvalidInput):
                        assistant_deepseek.interpret(**kwargs)
                    self.assertEqual(transport.calls, [])
                    self.assertEqual(AiBudget.current().spent_micros, before)
                    self.assertEqual(AiLedger.objects.latest("pk").status, "void")
                    print(f"T13 input boundary: measured={oversized.input_bytes}, sends=0, spent delta=0")
            self.assertEqual(AiBudget.current().reserved_micros, 0)

    def test_interrupted_requests_recover_by_phase_and_fresh_requests_stay_inflight(self):
        from datetime import timedelta
        from django.utils import timezone
        from aiadapter.errors import AiInFlight, LiveDisabledError
        from . import ai_services, management_metrics
        from .idempotency import payload_hash
        for phase in ("reserved", "dispatched"):
            reservation, blockers = ai_services._reserve_for_call(config=config(), is_mock=False, stage=assistant_deepseek.STAGE)
            self.assertFalse(blockers)
            row = IdempotencyRecord.objects.create(owner=self.user, scope="assistant-deepseek", key=phase,
                payload_hash=payload_hash({"trip": None, "message": "你好", "context": {}}),
                response_json={"phase": phase, "call_uid": reservation.call_uid,
                               f"{phase}_at": timezone.now().isoformat()})
            kwargs = dict(message="你好", context={}, user=self.user, trip_id=None, request_key=phase)
            with self.assertRaises(AiInFlight):
                assistant_deepseek.interpret(**kwargs)
            self.assertEqual(management_metrics.assistant_summary()["processing"], 1)
            row.response_json[f"{phase}_at"] = (timezone.now() - timedelta(seconds=301)).isoformat()
            row.save(update_fields=["response_json"])
            with patch("planning.ai_services.build_client", side_effect=AssertionError("must not redispatch")):
                for _ in range(2):
                    with self.assertRaises(LiveDisabledError):
                        assistant_deepseek.interpret(**kwargs)
            ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
            self.assertEqual(ledger.status, "void" if phase == "reserved" else "settled")
            self.assertEqual(ledger.settled_micros, 0 if phase == "reserved" else ledger.reserved_micros)
            self.assertEqual(ledger.cost_basis, "reserved")
            self.assertEqual(ledger.usage, {})
            self.assertEqual(AiBudget.current().reserved_micros, 0)

    def test_dispatch_is_persisted_before_client_exception_and_keeps_conservative_cost(self):
        client = DeepSeekClient(config(), MockTransport([]))
        def interrupt(**kwargs):
            row = IdempotencyRecord.objects.get(scope="assistant-deepseek", key="dispatch-failure")
            self.assertEqual(row.response_json["phase"], "dispatched")
            self.assertTrue(row.response_json["call_uid"])
            raise RuntimeError("injected dispatch interruption")
        with patch("planning.ai_services.build_client", return_value=client), patch.object(client, "chat_messages", side_effect=interrupt):
            with self.assertRaises(RuntimeError):
                assistant_deepseek.interpret(message="你好", context={}, user=self.user,
                                            trip_id=None, request_key="dispatch-failure")
        ledger = AiLedger.objects.latest("pk")
        self.assertEqual(ledger.status, "settled")
        self.assertEqual(ledger.settled_micros, ledger.reserved_micros)
        self.assertEqual(ledger.cost_basis, "reserved")

    def test_pre_dispatch_exception_releases_reservation_and_is_terminal(self):
        transport = MockTransport([])
        client = DeepSeekClient(config(), transport)
        with patch("planning.ai_services.build_client", return_value=client), patch.object(
            assistant_deepseek, "build_request", side_effect=RuntimeError("injected build failure")
        ):
            with self.assertRaises(RuntimeError):
                assistant_deepseek.interpret(message="你好", context={}, user=self.user,
                                            trip_id=None, request_key="build-failure")
        self.assertEqual(transport.calls, [])
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertEqual(AiLedger.objects.latest("pk").status, "void")
        row = IdempotencyRecord.objects.get(scope="assistant-deepseek", key="build-failure")
        self.assertEqual(row.response_json["phase"], "settled")
        self.assertEqual(row.response_json["error"], "system_error")

    def test_same_draft_continues_after_queries_and_long_explanation(self):
        from catalog.models import Place
        for code in ("CS-REAL-10","CS-REAL-32"):
            CandidateEntry.objects.create(owner=self.user,place=Place.objects.get(code=code))
        turns = [
            ("按我收藏的景点安排。",[("use_saved_places",{})]),
            ("11月21日到23日在长沙自驾，从五一广场出发，住在五一广场附近。第一天早上八点走，最后一天晚上九点前回来，单人门票预算100元。",
             [("update_plan",{"departure_date":"2026-11-21","return_date":"2026-11-23","origin_code":ORIGIN,
               "lodging_code":ORIGIN,"depart":"08:00","deadline":"21:00","budget_yuan":"100"})]),
            ("顺便查下动物园门票，再把最后返回改成八点半。",[("update_plan",{"deadline":"20:30"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"})]),
            ("顺便查下动物园门票，再把最后返回改成八点半。",[("update_plan",{"deadline":"20:30"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"})]),
            ("你先说说为什么这么安排。",[("chat",{"reply":"我来解释这次安排。"}),
               ("find_places",{"query":"CS-REAL-10","trip_date":"2026-11-21"}),
               ("find_places",{"query":"CS-REAL-32","trip_date":"2026-11-21"})]),
            ("预算两个人一共300，包括酒店和油费。",[("update_plan",{"uncertain_fields":["budget_yuan"]})]),
            ("酒店和油费不用管，单人门票预算150元。",[("update_plan",{"budget_yuan":"150"})]),
            ("长沙生态动物园必须去，烈士公园看时间安排。",[("update_plan",{'add_must_visit':["CS-REAL-10"]})]),
            ("能继续吗",[("update_plan",{"reply":"可以继续，条件已保留。","uncertain_fields":["interest_tags","reservation_preference"]})]),
        ]
        cfg = config()
        self.assertEqual(cfg.max_input_bytes,24000)
        transport = MockTransport([response_for(calls) for _,calls in turns])
        with (patch("planning.ai_services.build_client",return_value=DeepSeekClient(cfg,transport)),
              patch("planning.ai_services.load_config",return_value=cfg)):
            page=self.client.get(reverse("planning:assistant"))
            for index,(message,_) in enumerate(turns):
                page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key":page.context["form_key"], "draft_version": page.context["draft_version"],"message":message}, follow=True)
                self.assertEqual(page.status_code,200)
                self.assertFalse(page.context.get("error"),f"turn {index}: {page.context.get('error')}")
                if index==5:
                    self.assertEqual(page.context["values"]["budget_yuan"],"100")
                    self.assertIn("budget_yuan",self.client.session["itinerary_assistant_new"]["uncertain_fields"])
            self.assertEqual(len(transport.calls),len(turns))
            self.assertTrue(page.context["can_generate"],"Optional interests must not block the complete conversation")
            state=self.client.session["itinerary_assistant_new"]
            generated=self.client.post(reverse("planning:assistant"),{"action":"generate","request_key":page.context["form_key"], "draft_version": page.context["draft_version"]})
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
            size=cfg.message_bytes(payload["messages"])+len(json.dumps(payload["tools"],ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(size,cfg.max_input_bytes)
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
                page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key":page.context["form_key"], "draft_version": page.context["draft_version"],"message":"继续聊"}, follow=True)
                self.assertFalse(page.context.get("error"),page.context.get("error"))
                self.assertEqual(page.context["values"],expected)
        self.assertEqual(len(transport.calls),16)
        state=self.client.session["itinerary_assistant_new"]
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
            page=self.client.post(reverse("planning:assistant"),{"action":"message","request_key":page.context["form_key"], "draft_version": page.context["draft_version"],"message":"你好"}, follow=True)
        self.assertEqual(page.context["values"],expected)
        self.assertContains(page,"出游条件已保留")
        self.assertContains(page,"引导规划、跨日规划")
        self.assertNotContains(page,"手动条件")
        self.assertNotIn("请缩短",page.context["error"])
        self.assertEqual(transport.calls,[])
        self.assertEqual(AiBudget.current().spent_micros,before)
        self.assertEqual(AiBudget.current().reserved_micros,0)
        self.assertEqual(AiLedger.objects.latest("pk").status,"void")
