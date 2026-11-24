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
from .test_realdata_business import ORIGIN, TEST_PASSWORD, V8ImportedCatalogMixin


class BudgetReceiptTests(SimpleTestCase):
    def test_t13_explanation_template_requires_whole_read_only_request(self):
        from .assistant_tools import wants_draft_explanation
        for message in ("解释一下当前安排，顺便把预算改成200", "为什么这样安排？查下动物园门票",
                        "说说规划思路并把出发改成22:00"):
            with self.subTest(message=message):
                self.assertFalse(wants_draft_explanation(message))
        for message in ("解释一下当前安排。", "你先说说为什么这么安排。", "请解释一下现在的规划思路"):
            with self.subTest(message=message):
                self.assertTrue(wants_draft_explanation(message))

    def test_unconfirmed_total_does_not_claim_a_per_person_conversion(self):
        result = normalize_decision({"tool": "update_plan", "arguments": {
            "budget_yuan": "300", "uncertain_fields": ["budget_yuan"]}},
            message="预算两个人一共300，包括酒店和油费。", context={"today": "2026-11-14"})
        arguments = result["arguments"]
        self.assertNotIn("budget_yuan", arguments)
        self.assertIn("budget_yuan", arguments["uncertain_fields"])
        self.assertNotIn("折算", " ".join(arguments.get("_notices", [])))

    def test_exposed_default_time_is_not_an_extra_user_correction_target(self):
        result = normalize_decision({"tool": "update_plan", "arguments": {"reply": "首日改8点", "depart": "08:00:00"}},
            message="不是九点，是八点，其他照旧。", context={"today": "2026-11-14",
                "conditions": {"depart": "09:00:00", "deadline": "22:00:00"},
                "multiday": {"daily_depart": "09:00:00", "daily_deadline": "18:00:00"},
                "default_fields": ["daily_depart", "daily_deadline"]})
        self.assertEqual(result["arguments"].get("depart"), "08:00:00")
        self.assertNotIn("daily_depart", result["arguments"])


class AssistantReceiptTests(V8ImportedCatalogMixin, TestCase):
    send_model = support.DeepSeekAssistantTests.send_model

    def test_t19_reply_layers_keep_optional_qa_after_backend_and_query(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "预算100，查动物园，兴趣待定", [
            ("find_places", {"query": "CS-REAL-10"}),
            ("update_plan", {"budget_yuan": "100", "uncertain_fields": ["interest_tags"],
                             "reply": "建议带好证件。"}),
        ])
        turn = page.context["chat_turns"][-1]
        reply = turn["reply"]
        self.assertIn("建议带好证件。", reply)
        self.assertLess(reply.index(turn["changes"]), reply.index("还需要"))
        self.assertLess(reply.index("还需要"), reply.index(turn["query_reply"]))
        self.assertLess(reply.index(turn["query_reply"]), reply.index("建议带好证件。"))
        self.assertEqual(reply.count(turn["query_reply"]), 1)

    def test_t19_repeated_backend_receipt_is_deduplicated_before_query_and_qa(self):
        from .assistant_views import _chat_reply
        reply = _chat_reply("chat", {"latest_changes": "实际变更", "turn_notices": ["后端提示", "后端提示"],
            "query_empty": "查询摘要", "next_label": "打开发布预览",
            "model_replies": ["后端提示", "问答补充", "问答补充"]}, {}, {})
        self.assertEqual(reply, "实际变更\n后端提示\n打开发布预览。\n查询摘要\n问答补充")

    def test_t18_booking_preference_conflict_keeps_other_edits(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "博物馆必去，预算100", [
            ("update_plan", {"add_must_visit": ["CS-REAL-04"], "budget_yuan": "100"})])
        page = self.send_model(page, "改为免预约，预算200，28号出发", [
            ("update_plan", {"reservation_preference": "not_required", "budget_yuan": "200", "trip_date": "2026-11-28"})])
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-28")
        self.assertNotEqual(page.context["values"].get("reservation_preference"), "not_required")
        self.assertIn("博物馆", page.context["chat_turns"][-1]["reply"])

    def test_t18_undated_booking_keeps_budget_and_settles_over_http(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "博物馆预约好了，预算100", [
            ("update_plan", {"add_candidates": ["CS-REAL-04"], "confirm_reservations": ["CS-REAL-04"], "budget_yuan": "100"})])
        self.assertEqual(page.context["values"]["budget_yuan"], "100")
        page = self.send_model(page, "30号出发", [("update_plan", {"trip_date": "2026-11-30"})])
        self.assertEqual(page.context["values"]["reservation_codes"], ["CS-REAL-04"])
        self.assertIn("闭馆", page.context["chat_turns"][-1]["reply"])

    def test_t18_missing_hints_follow_canonical_readiness(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号出发", [
            ("update_plan", {"trip_date": "2026-11-28"})])
        session = self.client.session
        state = session["itinerary_assistant_new"]
        state["values"].update(origin_code=ORIGIN, budget_yuan="100", depart="09:00", deadline="20:00")
        session["itinerary_assistant_new"] = state
        session.save()
        page = self.client.get(reverse("planning:assistant"))
        for field in ("origin_code", "budget_yuan", "depart", "deadline"):
            self.assertIn(field, page.context["missing_keys"])

    def test_t15_conflicting_planning_reply_is_not_persisted_or_reused(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号出发，预算100元，去湖南省博物馆", [
            ("update_plan", {"trip_date": "2026-11-28", "budget_yuan": "100", "add_candidates": ["CS-REAL-04"]})])
        for message, proposal, expected in (
            ("酒店预算400元", {"budget_yuan": "400", "uncertain_fields": ["budget_yuan"]}, "100"),
            ("2月30号出发", {"trip_date": "2026-02-30"}, "100"),
            ("从未知地点出发", {"origin_code": "UNKNOWN"}, "100"),
            ("12月5号预约了博物馆", {"confirm_reservations": ["2026-12-05 CS-REAL-04"]}, "100"),
        ):
            with self.subTest(message=message):
                page = self.send_model(page, message, [
                    ("update_plan", {**proposal, "reply": "错误成功声称：已记下400元，按单日安排。"}),
                    ("chat", {"reply": "参观请带好证件。"}),
                ])
                reply = page.context["chat_turns"][-1]["reply"]
                self.assertNotIn("错误成功声称", reply)
                self.assertIn("参观请带好证件。", reply)
                self.assertEqual(page.context["values"]["budget_yuan"], expected)
                self.assertEqual(page.context["values"]["trip_date"], "2026-11-28")
                self.assertFalse(page.context["values"].get("reservation_codes"))
                page = self.client.get(reverse("planning:assistant"))
                self.assertEqual(page.context["chat_turns"][-1]["reply"], reply)
        self.send_model(page, "继续", [("chat", {"reply": "继续交流。"})])
        self.assertNotIn("错误成功声称", json.dumps(self.last_transport.calls[0]["payload"]["messages"], ensure_ascii=False))

    def test_t15_mixed_times_and_remaining_booking_preference_over_http(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "28号08:30出发晚上8点回来去湖南博物馆", [("update_plan", {
                "trip_date": "2026-11-28", "depart": "08:30", "deadline": "20:00",
                'add_candidates': ["CS-REAL-04"]})])
        self.assertEqual(page.context["values"]["depart"][:5], "08:30")
        self.assertEqual(page.context["values"].get("deadline", "")[:5], "20:00")
        for pronoun in ("剩下的", "剩下", "另外"):
            page = self.send_model(page, f"湖南博物馆28号已经预约好了，{pronoun}帮我安排不用预约的景点", [
                ("update_plan", {'confirm_reservations': ["CS-REAL-04"], "reservation_preference": "not_required"})])
            self.assertEqual(page.context["values"]["reservation_codes"], ["CS-REAL-04"])
            self.assertIn("CS-REAL-04", page.context["values"]["candidate_codes"])

    def test_t15_draft_rejection_suppresses_planning_reply_but_keeps_chat(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号去湖南博物馆", [
            ("update_plan", {"trip_date": "2026-11-28", 'add_candidates': ["CS-REAL-04"]})])
        page = self.send_model(page, "长沙博物馆已经预约了", [
            ("update_plan", {'confirm_reservations': ["CS-REAL-21"], "reply": "错误成功声称：已确认长沙博物馆预约。"}),
            ("chat", {"reply": "请带好证件。"})])
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertFalse(page.context["values"].get("reservation_codes"))
        self.assertIn("不在候选清单", reply)
        self.assertNotIn("错误成功声称", reply)
        self.assertIn("请带好证件。", reply)

    def test_t15_recommend_adds_to_three_or_more_candidates_with_filters(self):
        from . import assistant_tools as tools
        from django.test import Client
        catalog = tools.catalog_for(None)
        for place in catalog["attractions"]:
            place.version = place.latest_version()
        for selected in (["CS-REAL-32", "CS-REAL-01", "CS-REAL-04"],
                         ["CS-REAL-32", "CS-REAL-01", "CS-REAL-04", "CS-REAL-21"]):
            with self.subTest(selected_count=len(selected)):
                self.client = Client()
                self.client.force_login(self.user)
                page = self.send_model(self.client.get(reverse("planning:assistant")),
                    "30号去湖南烈士公园、长沙世界之窗、湖南博物馆和长沙博物馆，两个博物馆已预约，不去长沙市靖港古镇，预算300元", [("update_plan", {
                        "trip_date": "2026-11-30", "budget_yuan": "300", 'add_candidates': selected,
                        'confirm_reservations': [code for code in selected if code in ("CS-REAL-04", "CS-REAL-21")],
                        'exclude_places': ["CS-REAL-08"], "reservation_preference": "not_required"})])
                state = {"values": dict(page.context["values"])}
                before = set(state["values"]["candidate_codes"])
                self.assertEqual(before, set(selected))
                tools.apply_recommendations(state, catalog, "recommend")
                self.assertTrue(before < set(state["values"]["candidate_codes"]))
                page = self.send_model(page, "再推荐几个免预约的景点", [("update_plan", {"recommendation_action": "recommend"})])
                values = page.context["values"]
                self.assertEqual(set(values["candidate_codes"]), set(state["values"]["candidate_codes"]))
                self.assertTrue(before < set(values["candidate_codes"]))
                self.assertIn("CS-REAL-10", values["recommended_codes"])
                self.assertNotIn("CS-REAL-08", values["candidate_codes"])
                self.assertNotIn("CS-REAL-04", values["recommended_codes"])
                self.assertNotIn("CS-REAL-21", values["recommended_codes"])
                self.assertLessEqual(sum(row["ticket"] for row in page.context["plan_card"]["places"]), 30000)
                self.assertTrue(all(row["reservation"] == "not_required" for row in page.context["plan_card"]["places"] if row["place"].code not in before))

    def test_t13_mixed_explanation_keeps_change_missing_and_conflict_receipts(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号去博物馆，预算100", [
            ("update_plan", {"trip_date": "2026-11-28", "budget_yuan": "100",
                           'add_candidates': ["CS-REAL-04"], 'add_must_visit': ["CS-REAL-04"]})])
        page = self.send_model(page, "解释一下当前安排，顺便把预算改成200", [
            ("update_plan", {"reply": "参观时建议留足休息时间。", "budget_yuan": "200"})])
        turn = page.context["chat_turns"][-1]
        self.assertFalse(turn["explanation"])
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        for text in ("已更新", "还需要", "出发地点", "需预约，目前尚未确认", "参观时建议留足休息时间。"):
            self.assertIn(text, turn["reply"])
        page = self.send_model(page, "解释一下当前安排，顺便把出发改成23:00，返回改成20:00", [
            ("update_plan", {"depart": "23:00", "deadline": "20:00"})])
        self.assertIn("出发时间不能晚于最晚返回时间", page.context["chat_turns"][-1]["reply"])
        page = self.send_model(page, "解释一下当前安排。", [("chat", {"reply": "模型错误地声称已生成路线"})])
        turn = page.context["chat_turns"][-1]
        self.assertTrue(turn["explanation"])
        self.assertIn("生成后才能看到具体路线", turn["reply"])
        self.assertIn("200", turn["reply"])
        self.assertNotIn("模型错误", turn["reply"])

    def test_t13_mixed_reply_layers_survive_refresh_and_next_request(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "28号去湖南省博物馆，预算100元", [("update_plan", {
                "trip_date": "2026-11-28", "budget_yuan": "100",
                'add_candidates': ["CS-REAL-04"], 'add_must_visit': ["CS-REAL-04"]})])
        supplement = "带孩子参观时，可以先看感兴趣的展厅，途中安排休息。"
        page = self.send_model(page, "预算改成200，湖南博物馆已预约，查下动物园门票，带孩子参观要注意什么？", [
            ("update_plan", {"budget_yuan": "200", 'confirm_reservations': ["CS-REAL-04"], "reply": supplement}),
            ("find_places", {"query": "CS-REAL-10"}),
            ("chat", {"reply": "具体展览内容请以场馆公告为准。"}),
        ])
        turn = page.context["chat_turns"][-1]
        reply = turn["reply"]
        layers = [turn["changes"], turn["notices"][-1], "还需要", turn["query_reply"],
                  supplement, "具体展览内容请以场馆公告为准。"]
        for layer in layers:
            self.assertIn(layer, reply)
        positions = [reply.index(layer) for layer in layers]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(reply.count(supplement), 1)
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        self.assertEqual(page.context["values"]["reservation_codes"], ["CS-REAL-04"])
        self.assertFalse(page.context["can_generate"])
        refreshed = self.client.get(reverse("planning:assistant"))
        self.assertEqual(refreshed.context["chat_turns"][-1]["reply"], reply)
        self.send_model(refreshed, "继续", [("chat", {"reply": "可以继续。"})])
        wire = self.last_transport.calls[0]["payload"]["messages"]
        self.assertIn({"role": "assistant", "content": reply}, wire)

    def test_single_and_multiday_preflight_names_explicit_conflicts(self):
        from . import assistant_tools as tools
        catalog = tools.catalog_for(None)
        for place in catalog["attractions"]:
            place.version = place.latest_version()
        for mode, code, day, depart, budget, expected in (
            ("single", "CS-REAL-21", "2026-11-30", "07:00", "100", ("长沙博物馆", "2026-11-30", "周一", "闭馆")),
            ("single", "CS-REAL-10", "2026-11-28", "22:00", "100", ("长沙生态动物园", "2026-11-28", "完整游览", "调整每日时间")),
            ("single", "CS-REAL-10", "2026-11-28", "07:00", "1", ("长沙生态动物园", "40.00", "1.00", "预算")),
            ("multiday", "CS-REAL-10", "2026-11-28", "07:00", "1", ("长沙生态动物园", "40.00", "1.00", "预算")),
        ):
            with self.subTest(mode=mode, code=code, depart=depart, budget=budget):
                state = {"values": {"trip_date": day, "origin_code": ORIGIN, "depart": depart,
                         "deadline": "23:00", "budget_yuan": budget, "candidate_codes": [code],
                         "must_visit_codes": [code], "reservation_codes": [code]}}
                if mode == "multiday":
                    state["multiday"] = {"departure_date": day, "return_date": "2026-11-30", "lodging_code": ORIGIN}
                draft = tools.draft_state(state)
                readiness = tools.draft_readiness(draft, catalog)
                self.assertFalse(readiness.ready)
                reply = tools.planning_reply(state, catalog, draft, readiness)
                for text in expected:
                    self.assertIn(text, reply)

    def test_required_venue_closed_on_every_day_is_explained(self):
        from types import SimpleNamespace
        from . import assistant_tools as tools
        from catalog.models import Place
        place = Place.objects.get(code="CS-REAL-21")
        version = place.latest_version()
        # A synthetic calendar overlay represents a venue with two closed dates;
        # no immutable catalog version is rewritten.
        facts = {field.attname: getattr(version, field.attname) for field in version._meta.fields}
        facts.update(place=place, closure_rules={"closed_dates": ["2026-11-28", "2026-11-29"]})
        place.version = SimpleNamespace(**facts)
        draft = tools.DraftState.from_session_dict({"trip_mode": "multiday", "departure_date": "2026-11-28",
            "return_date": "2026-11-29", "candidate_codes": [place.code], "must_visit_codes": [place.code]})
        reply = " ".join(tools.draft_conflicts(draft, [place]))
        for text in ("长沙博物馆", "全部行程日", "2026-11-28", "2026-11-29", "闭馆"):
            self.assertIn(text, reply)

    def test_single_day_search_failure_names_required_ticket_cost(self):
        from datetime import date
        from . import services, search_services
        from .models import Trip, SearchRun

        trip = Trip.objects.create(owner=self.user, name="门票不足", trip_date=date(2026, 11, 28))
        services.confirm_conditions(user=self.user, trip=trip, expected_revision=trip.revision, data={
            "origin_code": ORIGIN, "depart_sod": 25200, "deadline_sod": 79200, "budget_cents": 100,
            'candidate_codes': ["CS-REAL-10"], 'must_visit_codes': ["CS-REAL-10"],
            "interest_tags": [], 'reservation_codes': [], "rest_intervals": [], "rest_node_codes": [],
        })
        search_services.run_genetic_search(user=self.user, trip=trip, expected_revision=trip.revision,
            request_key="t10-single-budget", params=search_services.DEFAULT_PARAMS, seed=26)
        result = SearchRun.objects.get(trip=trip).best_result
        message = " ".join(item["message"] for item in result["conflicts"])
        for text in ("长沙生态动物园", "40.00", "1.00", "单人门票预算"):
            self.assertIn(text, message)

    def test_1301_budget_and_closed_monday_booking_replay(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "11月28号出发，30号回来，从五一广场出发，早上七点出发，晚上十点回来，长沙博物馆必去", [
                ("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                 "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                 'add_candidates': ["CS-REAL-21", "CS-REAL-04"], 'add_must_visit': ["CS-REAL-21"]})])
        page = self.send_model(page,
            "预算1w，住宿也在五一广场附近，全部都已经预约，湖南博物馆预约在28号早上八点，长沙博物馆预约在30号早上十点", [
                ("update_plan", {"budget_yuan": "10000",
                 "lodging_code": ORIGIN, "confirm_reservations": ["2026-11-28 CS-REAL-04", "2026-11-30 CS-REAL-21"]})])
        draft = self.client.session["itinerary_assistant_new"]["draft"]
        self.assertEqual(draft["budget_yuan"], "10000")
        reply = page.context["chat_turns"][-1]["reply"]
        for text in ("长沙博物馆", "2026-11-30", "周一", "闭馆", "更换预约日期", "取消必去"):
            self.assertIn(text, reply)
        self.assertFalse(page.context["can_generate"])
        page = self.client.post(reverse("planning:assistant"), {
            "action": "generate", "request_key": page.context["form_key"],
            "draft_version": page.context["draft_version"],
        })
        self.assertEqual(page.status_code, 302)
        page = self.client.get(page.url)
        for text in ("长沙博物馆", "2026-11-30", "闭馆"):
            self.assertIn(text, page.context["error"])

    def test_1295_original_message_replay_records_budget_and_relative_return(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "从五一广场附近出发，早上七点出发，后天晚上十点前回来，预算1w，景点选择长沙博物馆和湖南省博物馆，其他景点你来推荐", [
                ("update_plan", {"reply": "好的，按周六（11月28日）从五一广场出发、早上7点出发、22点前返回，已记下长沙博物馆和湖南省博物馆，我再补几个适合亲子的景点。",
                 "departure_date": "2026-11-28", "return_date": "2026-11-30", "budget_yuan": "10000",
                 "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                 "add_must_visit": ["CS-REAL-21", "CS-REAL-04"],
                 "add_candidates": ["CS-REAL-21", "CS-REAL-04", "CS-REAL-10", "CS-REAL-22", "CS-REAL-23", "CS-REAL-01"],
                 "uncertain_fields": ["reservation_preference"]})])
        state = self.client.session["itinerary_assistant_new"]
        self.assertEqual(state["draft"]["budget_yuan"], "10000")
        self.assertEqual(state["draft"]["return_date"], "2026-11-30")
        self.assertEqual(state["draft"]["trip_mode"], "multiday")
        self.assertEqual(state["draft"]["depart"], "07:00:00")
        self.assertEqual(state["draft"]["deadline"], "22:00:00")
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertNotIn("还需要单人门票预算", reply)
        self.assertNotIn("预约偏好", reply)
        self.assertFalse(page.context["can_generate"])  # Lodging and actual bookings still required.

    def test_optional_reservation_preference_does_not_block_or_ask(self):
        page = self.send_model(self.draft(), "其他不变", [("update_plan", {
            "reply": "好的", "uncertain_fields": ["reservation_preference", "interest_tags"]})])
        self.assertTrue(page.context["can_generate"])
        self.assertNotIn("预约偏好", page.context["chat_turns"][-1]["reply"])
        page = self.client.get(reverse("planning:assistant"))
        self.assertTrue(page.context["can_generate"])
        self.assertNotIn("预约偏好", page.context["chat_turns"][-1]["reply"])

    def test_budget_clarification_explains_scope_even_without_a_model_amount(self):
        for mode in ("single", "multiday"):
            for message in ("酒店预算400元", "预算200以下可以吗", "预算可能500"):
                with self.subTest(mode=mode, message=message):
                    self.client.session.flush()
                    self.client.force_login(self.user)
                    page = self.client.get(reverse("planning:assistant"))
                    arguments = {"uncertain_fields": ["budget_yuan"]}
                    if mode == "multiday":
                        arguments.update(departure_date="2026-11-28", return_date="2026-11-30")
                    page = self.send_model(page, message, [("update_plan", arguments)])
                    self.assertFalse(page.context["can_generate"])
                    reply = page.context["chat_turns"][-1]["reply"]
                    for word in ("单人门票预算", "住宿", "餐饮", "交通", "确认"):
                        self.assertIn(word, reply)
                    refreshed = self.client.get(reverse("planning:assistant"))
                    self.assertIn("不含", refreshed.context["chat_turns"][-1]["reply"])

    def draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "11月21日到23日从五一广场自驾，住五一广场附近，首日8点出发，最后一天晚上9点返回，单人门票预算100元，想去烈士公园。", [
                ("update_plan", {"departure_date": "2026-11-21", "return_date": "2026-11-23",
                 "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "08:00", "deadline": "21:00",
                 "budget_yuan": "100", 'add_candidates': ["CS-REAL-32"]})])

    def query_and_edit(self, page):
        return self.send_model(page, "顺便查下动物园门票，再把最后返回改成八点半。", [
            ("update_plan", {"deadline": "20:30"}),
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-21"}),
        ])

    def test_mixed_query_receipt_survives_refresh_and_reaches_next_model_turn(self):
        page = self.query_and_edit(self.draft())
        self.assertEqual(page.context["values"]["deadline"], "20:30:00")
        reply = page.context["chat_turns"][-1]["reply"]
        stored = self.client.session["itinerary_assistant_new"]
        self.assertEqual(stored["draft"]["deadline"], "20:30:00")
        self.assertEqual(stored["chat_turns"][-1]["reply"], reply)
        self.assertTrue(page.context["can_generate"])
        self.assertIn("长沙生态动物园", reply)
        self.assertIn("40.00", reply)
        self.assertContains(page, 'id="assistant-place-title"')
        page = self.client.get(reverse("planning:assistant"))
        self.assertEqual(page.context["chat_turns"][-1]["reply"], reply)

        def provider(**kwargs):
            self.assertEqual(kwargs["context"]["conditions"]["deadline"], "20:30:00")
            self.assertEqual(kwargs["context"]["conversation"][-1]["content"], reply)
            text = json.dumps(kwargs["context"]["conversation"], ensure_ascii=False)
            self.assertIn("长沙生态动物园", text)
            self.assertIn("40.00", text)
            return {"tool": "chat", "arguments": {"reply": "查询结果已经保留。"}}
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.post(reverse("planning:assistant"), {"action": "message",
                "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], "message": "你刚才查到了什么？"}, follow=True)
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
                "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], "message": "你先说说为什么这么安排。"}, follow=True)
        state = self.client.session["itinerary_assistant_new"]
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
    def test_uat3_remove_restore_refresh_in_both_viewports_and_paths(self):
        from tempfile import TemporaryDirectory
        from .assistant_draft import DraftState
        from .assistant_tools import draft_state, project_draft
        from .models import AiBudget, AiLedger

        AiBudget.current()
        budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
        with (TemporaryDirectory(prefix="duantu-uat3-") as output,
              self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "chat", "arguments": {"reply": "未调用"}})):
            for mode in ("uat3", "uat3-nojs"):
                for width in (1440, 390):
                    with self.subTest(mode=mode, width=width):
                        session = self.client.session
                        state = {"revision": None, "assisted": True}
                        project_draft(state, DraftState(candidate_codes=("CS-REAL-32",)))
                        session["itinerary_assistant_new"] = state
                        session.save()
                        with patch("planning.assistant_tools.interpret") as interpret:
                            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                                self.live_server_url, self.user.username, TEST_PASSWORD, output, mode,
                                session.session_key, str(width)], capture_output=True, encoding="utf-8", timeout=90)
                            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                            interpret.assert_not_called()
                        draft = draft_state(self.client.session["itinerary_assistant_new"])
                        self.assertEqual(draft.version, 2)
                        self.assertEqual(draft.candidate_codes, ("CS-REAL-32",))
                        self.assertEqual(draft.excluded_codes, ())
        self.assertEqual(list(AiBudget.objects.values()), budgets)
        self.assertEqual(list(AiLedger.objects.values()), ledgers)

    def test_t22_single_undated_booking_cancel_in_both_viewports_and_submission_paths(self):
        from tempfile import TemporaryDirectory
        from .assistant_draft import DraftState, PendingQuestion, Reservation
        from .assistant_tools import draft_state, project_draft
        from .models import AiBudget, AiLedger

        budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
        with (TemporaryDirectory(prefix="duantu-t22-") as output,
              self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "chat", "arguments": {"reply": "未调用"}})):
            for mode in ("t22", "t22-nojs"):
                for width in (1440, 390):
                    with self.subTest(mode=mode, width=width):
                        session = self.client.session
                        state = {"revision": None, "assisted": True}
                        project_draft(state, DraftState(candidate_codes=("CS-REAL-04",),
                            reservations=(Reservation("CS-REAL-04"),),
                            pending_question=PendingQuestion("reservations", ("CS-REAL-04",)),
                            uncertain_fields=("reservations",)))
                        session["itinerary_assistant_new"] = state
                        session.save()
                        with patch("planning.assistant_tools.interpret") as interpret:
                            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                                self.live_server_url, self.user.username, TEST_PASSWORD, output, mode,
                                session.session_key, str(width)], capture_output=True, encoding="utf-8", timeout=90)
                            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                            interpret.assert_not_called()
                        draft = draft_state(self.client.session["itinerary_assistant_new"])
                        self.assertEqual(draft.version, 1)
                        self.assertEqual(draft.reservations, ())
                        self.assertIsNone(draft.pending_question)
                        self.assertNotIn("reservations", draft.uncertain_fields)
        self.assertEqual(list(AiBudget.objects.values()), budgets)
        self.assertEqual(list(AiLedger.objects.values()), ledgers)

    def test_t21_async_full_journey_in_both_viewports(self):
        from tempfile import TemporaryDirectory
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        with TemporaryDirectory(prefix="duantu-t21-") as output:
            for width in (1440, 390):
                with self.subTest(width=width):
                    session = self.client.session
                    session.pop("itinerary_assistant_new", None)
                    session.save()
                    trip = self.running_trip(f"t21-{width}")
                    turns = [
                        [("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                            "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "08:00", "deadline": "20:00",
                            "budget_yuan": "200", "add_candidates": ["CS-REAL-04", "CS-REAL-32"]})],
                        [("find_places", {"query": "CS-REAL-32"})],
                        [("chat", {"reply": "参观时可以适当休息。"})],
                        [("find_trips", {})],
                        [("chat", {"reply": "出游前请核对开放时间。"})],
                        [("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "09:10"})],
                    ]
                    cfg = config()
                    transport = MockTransport([response_for(calls) for calls in turns])
                    with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
                          patch("planning.ai_services.load_config", return_value=cfg)):
                        run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                            self.live_server_url, self.user.username, TEST_PASSWORD, output, "t21",
                            reverse("planning:assistant_trip", args=[trip.pk]), str(width)],
                            capture_output=True, encoding="utf-8", timeout=120)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(len(transport.calls), 6)

    def running_trip(self, key):
        from datetime import date
        from execution import services as execution_services
        from . import search_services, services as planning_services
        from .models import Trip
        from .test_realdata_business import ROUTE_TODAY
        trip = Trip.objects.create(
            owner=self.user, name="执行态互斥锁回归", trip_date=date(2026, 10, 31),
        )
        planning_services.confirm_conditions(
            user=self.user, trip=trip, expected_revision=trip.revision,
            data={
                "origin_code": ORIGIN, "depart_sod": 9 * 3600, "deadline_sod": 18 * 3600,
                "budget_cents": 10000, 'candidate_codes': list(ROUTE_TODAY),
                'must_visit_codes': [ROUTE_TODAY[0]], "interest_tags": [],
                'reservation_codes': [ROUTE_TODAY[0]], "rest_node_codes": [], "rest_intervals": [],
            },
            trip_date=date(2026, 10, 31),
        )
        result, _ = search_services.run_genetic_search(
            user=self.user, trip=trip, expected_revision=trip.revision,
            request_key=key + "-search", params=search_services.DEFAULT_PARAMS, seed=7,
        )
        self.assertTrue(result.get("ok"), result)
        trip.refresh_from_db()
        planning_services.adopt_preview(
            user=self.user, trip=trip, preview_id=result["preview_id"],
            expected_revision=trip.revision, request_key=key + "-adopt",
        )
        trip.refresh_from_db()
        execution_services.start_trip(
            user=self.user, trip=trip, expected_revision=trip.revision,
            request_key=key + "-start",
        )

        return trip

    def test_t20_multiday_shortcuts_and_error_prg_with_and_without_js(self):
        from tempfile import TemporaryDirectory
        from .models import AiBudget, AiLedger

        budgets, ledgers = list(AiBudget.objects.values()), list(AiLedger.objects.values())
        with (TemporaryDirectory(prefix="duantu-t20-") as output,
              self.settings(ITINERARY_ASSISTANT_PROVIDER=lambda **kw: {"tool": "chat", "arguments": {"reply": "未调用"}})):
            for mode in ("t20", "t20-nojs"):
                for width in (1440, 390):
                    session = self.client.session
                    session["itinerary_assistant_new"] = {"revision": None, "assisted": True,
                        "values": {"origin_code": ORIGIN, "depart": "09:00", "deadline": "20:00",
                                   "budget_yuan": "100", "candidate_codes": ["CS-REAL-04"]},
                        "multiday": {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                            "lodging_code": ORIGIN, "undated_reservation_codes": ["CS-REAL-04"]},
                        "chat_turns": [{"user": "三日安排", "reply": "请核对条件", "tool": "chat"}]}
                    session.save()
                    with patch("planning.assistant_tools.interpret") as interpret:
                        run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                            self.live_server_url, self.user.username, TEST_PASSWORD, output, mode,
                            session.session_key, str(width)], capture_output=True, encoding="utf-8", timeout=90)
                        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                        interpret.assert_not_called()
                    stored = self.client.session["itinerary_assistant_new"]
                    self.assertEqual(stored["version"], 1)
                    self.assertEqual(len(stored["chat_turns"]), 1)
        self.assertEqual(list(AiBudget.objects.values()), budgets)
        self.assertEqual(list(AiLedger.objects.values()), ledgers)

    def test_t15_authoritative_receipts_and_incremental_recommendation_in_both_viewports(self):
        from tempfile import TemporaryDirectory
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        wrong = "错误成功声称：已记下400元，按单日安排。"
        turns = [
            [("update_plan", {"trip_date": "2026-11-28", "origin_code": ORIGIN,
                "depart": "08:30", "deadline": "20:00", "budget_yuan": "300",
                "add_candidates": ["CS-REAL-04", "CS-REAL-01", "CS-REAL-32"],
                "exclude_places": ["CS-REAL-08"], "reply": "建议途中适当休息。"})],
            [("update_plan", {"budget_yuan": "400", "uncertain_fields": ["budget_yuan"], "reply": wrong})],
            [("update_plan", {"budget_yuan": "10000"}), ("chat", {"reply": "参观请带好证件。"})],
            [("update_plan", {"confirm_reservations": ["CS-REAL-04"], "reservation_preference": "not_required"})],
            [("update_plan", {"recommendation_action": "recommend"})],
            [("update_plan", {"return_date": "2026-11-30"})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        with (TemporaryDirectory(prefix="duantu-t15-") as output,
              patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url, self.user.username, TEST_PASSWORD, output, "t15"],
                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 6)

    def test_t13_layered_reply_and_mixed_explanation_in_both_viewports(self):
        from tempfile import TemporaryDirectory
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        turns = [
            [("update_plan", {"trip_date": "2026-11-28", "budget_yuan": "100",
                'add_candidates': ["CS-REAL-04"], 'add_must_visit': ["CS-REAL-04"]})],
            [("update_plan", {"budget_yuan": "200", 'confirm_reservations': ["CS-REAL-04"],
                "reply": "带孩子参观时，建议先看感兴趣的展厅。"}),
             ("find_places", {"query": "CS-REAL-10"})],
            [("update_plan", {"budget_yuan": "250", "reply": "参观中可以适当休息。"})],
            [("chat", {"reply": "模型错误声称已生成路线"})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        with (TemporaryDirectory(prefix="duantu-t13-") as output,
              patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url, self.user.username, TEST_PASSWORD, output, "t13"],
                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 4)

    def test_t14_lodging_overlap_adjust_lock_and_pageshow_in_both_viewports(self):
        from tempfile import TemporaryDirectory
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        trip = self.running_trip("t14-browser")

        turns = [
            [("update_plan", {
                "departure_date": "2026-11-28", "return_date": "2026-11-29",
                "origin_code": ORIGIN, "lodging_code": "CS-REAL-04",
                "depart": "08:00", "deadline": "20:00", "budget_yuan": "200",
                'add_candidates': ["CS-REAL-04", "CS-REAL-32"],
                'add_must_visit': ["CS-REAL-04"],
            })],
            [("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "09:10"})],
            [("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "09:10"})],
            [("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "09:10"})],
            [("chat", {"reply": "参观时可以适当休息。"})],
            [("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "09:10"})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        trip_url = reverse("planning:assistant_trip", args=[trip.pk])
        with (TemporaryDirectory(prefix="duantu-t14-") as output,
              patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(
                ["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                 self.live_server_url, self.user.username, TEST_PASSWORD, output, "t14", trip_url],
                capture_output=True, encoding="utf-8", timeout=120,
            )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 6)

    def test_t11_recommend_replace_and_cancel_undated_booking_in_both_viewports(self):
        from tempfile import TemporaryDirectory
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        turns = [
            [("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                "budget_yuan": "220", 'add_candidates': ["CS-REAL-04", "CS-REAL-01"],
                'add_must_visit': ["CS-REAL-04"], 'exclude_places': ["CS-REAL-10"]})],
            [("update_plan", {"recommendation_action": "recommend", 'exclude_places': []})],
            [("update_plan", {"recommendation_action": "replace", 'exclude_places': []})],
            [("update_plan", {'confirm_reservations': ["CS-REAL-04"]})],
            [("update_plan", {"cancel_reservations": ["CS-REAL-04"]})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        with (TemporaryDirectory(prefix="duantu-t11-") as output,
              patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url, self.user.username, TEST_PASSWORD, output, "t11"],
                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 5)

    def test_t10_closed_booking_and_budget_in_both_viewports(self):
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        turns = [
            [("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-30",
              "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
              'add_candidates': ["CS-REAL-21", "CS-REAL-04"], 'add_must_visit': ["CS-REAL-21"]})],
            [("update_plan", {"budget_yuan": "10000",
              "lodging_code": ORIGIN, "confirm_reservations": ["2026-11-28 CS-REAL-04", "2026-11-30 CS-REAL-21"]})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url, self.user.username, TEST_PASSWORD,
                str(Path(os.environ.get("TRAVEL_TEST_ARTIFACTS", str(settings.BASE_DIR / ".local-run"))) / "assistant-t10"), "t10"],
                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 2)

    def test_t9_original_replay_optional_readiness_and_budget_scope_in_both_viewports(self):
        from aiadapter import DeepSeekClient, MockTransport
        from .test_ai_adapter import config
        from .test_assistant_request_budget import response_for

        turns = [
            [("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-30", "budget_yuan": "10000",
              "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
              "add_must_visit": ["CS-REAL-21", "CS-REAL-04"],
              "add_candidates": ["CS-REAL-21", "CS-REAL-04", "CS-REAL-10", "CS-REAL-22", "CS-REAL-23", "CS-REAL-01"],
              "uncertain_fields": ["reservation_preference"]})],
            [("update_plan", {"lodging_code": ORIGIN, "replace_candidates": ["CS-REAL-32"],
              "uncertain_fields": ["reservation_preference", "interest_tags"]})],
            [("update_plan", {"uncertain_fields": ["budget_yuan"]})],
        ]
        cfg = config()
        transport = MockTransport([response_for(calls) for calls in turns])
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            run = subprocess.run(["node", str(Path(__file__).with_name("assistant_receipts_browser.cjs")),
                self.live_server_url, self.user.username, TEST_PASSWORD,
                str(Path(os.environ.get("TRAVEL_TEST_ARTIFACTS", str(settings.BASE_DIR / ".local-run"))) / "assistant-t9"), "t9"],
                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(transport.calls), 3)

    def test_mixed_queries_explanations_and_budget_receipts_are_visible(self):
        from aiadapter import DeepSeekClient, MockResponse, MockTransport
        from .test_ai_adapter import chat_body, config

        planning = ("update_plan", {"departure_date":"2026-11-21","return_date":"2026-11-23",
            "origin_code":ORIGIN,"lodging_code":ORIGIN,"depart":"08:00","deadline":"21:00",
            "budget_yuan":"100",'add_candidates':["CS-REAL-32"]})
        mixed = [("update_plan", {"deadline":"20:30"}),
                 ("find_places", {"query":"CS-REAL-10","trip_date":"2026-11-21"})]
        turns = [[planning], mixed, mixed, [("chat", {"reply":"每天8点出发"})],
                 [("update_plan", {"uncertain_fields": ["budget_yuan"]})],
                 [("update_plan", {"budget_yuan":"150"})]]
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
        self.assertEqual(len(transport.calls),6)
