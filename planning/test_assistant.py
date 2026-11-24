from datetime import date
from pathlib import Path
import json
import subprocess
from unittest.mock import Mock, patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase, override_settings
from django.urls import reverse

from aiadapter import DeepSeekClient, MockResponse, MockTransport
from aiadapter.errors import BudgetExhausted
from catalog.models import Place
from sharing.models import PublicRoute

from . import assistant_deepseek
from .errors import InvalidInput
from .models import AiBudget, AiLedger, MultiDayPlan, SearchRun, Trip
from .test_ai_adapter import chat_body, config
from .test_realdata_business import ORIGIN, ROUTE_TODAY, TEST_PASSWORD, V8ImportedCatalogMixin


class AssistantTests(V8ImportedCatalogMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")

    def post(self, page, action, **values):
        response = self.client.post(page.request["PATH_INFO"], {
            "action": action, "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], **values,
        })
        if response.status_code == 302 and (action in ("message", "use_saved") or
                                            action == "generate" and response.url == self.url):
            return self.client.get(response.url)
        return response

    def form_conditions(self, **changes):
        return {
            "trip_date": "2026-10-31", "origin_code": ORIGIN,
            "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
            "candidate_codes": list(ROUTE_TODAY), "must_visit_codes": [ROUTE_TODAY[0]],
            "reservation_codes": [ROUTE_TODAY[0]],
            **changes,
        }

    def conditions(self, **changes):
        return {"trip_date": "2026-10-31", "origin_code": ORIGIN,
                "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                "add_candidates": list(ROUTE_TODAY), "add_must_visit": [ROUTE_TODAY[0]],
                "confirm_reservations": [ROUTE_TODAY[0]], **changes}

    def provider(self, tool, arguments):
        return self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": tool, "arguments": arguments,
        }))

    def create_and_adopt(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", self.conditions(confirm_reservations=[])):
            page = self.post(page, "message", message="10月31日去湖南美术馆和烈士公园，美术馆必去")
        with self.provider("update_plan", {'confirm_reservations': [ROUTE_TODAY[0]]}):
            page = self.post(page, "message", message="全部都预约了")
        result = self.post(page, "generate")
        self.assertEqual(result.status_code, 302, result.context.get("error") if result.context else None)
        route = self.client.get(result.url)
        trip = route.context["trip"]
        response = self.client.post(reverse("planning:guided_adopt", args=[trip.pk]), {
            "preview_id": route.context["latest_preview"].pk,
            "expected_revision": trip.revision, "request_key": "assistant-test-adoption",
        })
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        self.assertIsNotNone(trip.adopted_plan_id)
        return trip

    def test_card_and_generation_share_draft_prerequisites(self):
        base = self.conditions(add_candidates=[ROUTE_TODAY[1]], add_must_visit=[], confirm_reservations=[])
        cross_day = {"departure_date": base["trip_date"], "return_date": "2026-11-03", "lodging_code": ORIGIN}
        cases = [
            ({**base, "depart": "19:00"}, "出发时间不能晚于最晚返回时间"),
            ({**base, **cross_day, "return_date": "2026-11-14"}, "2 至 14 天"),
            ({**base, **cross_day, "daily_depart": "17:00", "daily_deadline": "16:00"}, "住宿地每日出发时间"),
            ({**base, **cross_day, "depart": "19:00"}, "首日出发时间"),
            ({**base, **cross_day, "deadline": "08:00"}, "返程日住宿地出发时间"),
            ({**base, 'add_candidates': ROUTE_TODAY[:]}, "请先确认预约"),
            ({**base, **cross_day, 'add_candidates': ROUTE_TODAY[:]}, "需预约，目前尚未确认"),
        ]
        for conditions, issue in cases:
            with self.subTest(issue=issue):
                conditions["add_candidates"] = list(conditions["add_candidates"])
                session = self.client.session
                session.pop("itinerary_assistant_new", None)
                session.save()
                page = self.client.get(self.url)
                with self.provider("update_plan", conditions):
                    page = self.post(page, "message", message="帮我安排这次出游")
                self.assertFalse(page.context["can_generate"])
                self.assertIn(issue, page.context["chat_turns"][-1]["reply"])
                self.assertNotContains(page, "确认并生成路线")
                refused = self.post(page, "generate")
                self.assertIn(issue, refused.context["error"])
                self.assertFalse(Trip.objects.filter(owner=self.user).exists())
                self.assertFalse(MultiDayPlan.objects.filter(owner=self.user).exists())

    def test_multiday_date_edit_preserves_only_bookings_inside_the_new_range(self):
        first, second = "CS-REAL-04", "CS-REAL-22"
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "departure_date": "2026-11-27", "return_date": "2026-11-29", "lodging_code": ORIGIN,
            "origin_code": ORIGIN, "depart": "08:00", "deadline": "20:00", "budget_yuan": "150",
            'add_candidates': [first, second],
            'confirm_reservations': [f"2026-11-28 {first}", f"2026-11-29 {second}"],
        }):
            page = self.post(page, "message", message="安排三天行程并记录这两处预约")
        self.assertTrue(page.context["can_generate"])
        with self.provider("update_plan", {"return_date": "2026-11-28"}):
            page = self.post(page, "message", message="改成28日返回")
        self.assertFalse(page.context["can_generate"])
        self.assertEqual(page.context["multiday"]["reservation_lines"], [f"2026-11-28 {first}"])
        self.assertIn("预约日期超出当前行程范围", page.context["chat_turns"][-1]["reply"])
        refreshed = self.client.get(self.url)
        self.assertEqual(refreshed.context["chat_turns"], page.context["chat_turns"])
        stored = self.client.session["itinerary_assistant_new"]
        self.assertEqual(stored["draft"]["reservations"], [{"code": first, "day": "2026-11-28"}])

    def test_legacy_draft_refresh_keeps_the_recorded_receipt_and_continues(self):
        page = self.client.get(self.url)
        session = self.client.session
        legacy_reply = "还需要核对行程；这是当时保存的回执。"
        session["itinerary_assistant_new"] = {
            "values": {"trip_date": "2026-10-31", "candidate_codes": [ROUTE_TODAY[1]]},
            "revision": None, "key": page.context["form_key"], "assisted": True, "show_conditions": True,
            "chat_turns": [{"tool": "update_plan", "user": "周六出游", "reply": legacy_reply}],
        }
        session.save()
        page = self.client.get(self.url)
        self.assertContains(page, legacy_reply)
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        provider = Mock(return_value={"tool": "update_plan", "arguments": {"budget_yuan": "150"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "message", message="单人门票预算150元")
        context = provider.call_args.kwargs["context"]
        self.assertEqual(context["conversation"][-1]["content"], legacy_reply)
        self.assertEqual(context["conditions"]["candidate_codes"], [ROUTE_TODAY[1]])
        stored = self.client.session["itinerary_assistant_new"]
        self.assertEqual(stored["draft"]["budget_yuan"], "150")
        self.assertEqual(page.context["values"]["budget_yuan"], "150")
        self.assertEqual(page.context["chat_turns"], stored["chat_turns"])

    def test_partial_conditions_then_confirmation_runs_ga_with_seed(self):
        page = self.client.get(self.url)
        self.assertContains(self.client.get(reverse("home")), self.url)
        with self.provider("update_plan", {"trip_date": "2026-10-31"}):
            page = self.post(page, "message", message="周六出游")
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        self.assertEqual(page.context["missing_keys"],
                         ["origin_code", "depart", "deadline", "budget_yuan", "candidate_codes"])
        page = self.client.get(self.url)
        self.assertNotContains(page, 'id="assistant-conditions"')
        self.assertContains(page, "还需要出发地点、出发时间、最晚返回、单人门票预算、想去的景点")
        self.assertContains(page, "周六出游")
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        with self.provider("update_plan", {
            "budget_yuan": "100", "depart": "09:00", 'add_candidates': list(ROUTE_TODAY),
            "seed_order": list(ROUTE_TODAY),
        }):
            page = self.post(page, "message", message="预算100元，9点出发，去这两个景点")
        self.assertEqual(page.context["values"]["depart"], "09:00:00")
        self.assertEqual(page.context["missing_keys"], ["origin_code", "deadline", "reservations"])
        missing = self.post(page, "generate")
        self.assertContains(missing, "出发地点、最晚返回")
        self.assertFalse(Trip.objects.exists())
        self.assertFalse(SearchRun.objects.exists())
        with self.provider("update_plan", self.conditions(confirm_reservations=[])):
            page = self.post(missing, "message", message="五一广场出发18点返回")
        with self.provider("update_plan", {'confirm_reservations': [ROUTE_TODAY[0]]}):
            page = self.post(page, "message", message="全部都预约了")
        result = self.post(page, "generate")
        self.assertEqual(result.status_code, 302, result.context.get("error") if result.context else None)
        run = SearchRun.objects.get()
        self.assertEqual(run.input_snapshot["seed_routes"], [list(ROUTE_TODAY)])
        self.assertEqual(run.input_snapshot["seed_sources"], ["assistant"])
        self.assertContains(self.client.get(result.url), "使用这条路线")
        repeated = self.post(page, "generate")
        self.assertEqual(repeated.url, result.url)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(SearchRun.objects.count(), 1)

    def test_unmatched_departure_offers_a_supported_origin(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {"uncertain_fields": ["origin_code"]}):
            page = self.post(page, "message", message="出发地点长沙动物园")
        self.assertIn("origin_code", page.context["missing_keys"])
        self.assertContains(page, "请回复「从五一广场附近出发」以确认起点。")
        with self.provider("update_plan", {"origin_code": ORIGIN}):
            page = self.post(page, "message", message="从五一广场附近出发")
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        self.assertNotIn("origin_code", page.context["missing_keys"])

    def test_conflicting_day_explains_previous_date_and_preserves_other_fields(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {"trip_date": "2026-11-14"}):
            page = self.post(page, "message", message="周六想带孩子在长沙玩")
        with self.provider("update_plan", {
            "origin_code": ORIGIN, "depart": "07:00", "deadline": "19:00", "budget_yuan": "10000",
            "uncertain_fields": ["trip_date"],
        }):
            page = self.post(page, "message", message="五一广场出发，早上七点吧，22号也行，晚上七点回来，预算1万")
        self.assertContains(page, "保留11月14日（周六），还是改成22号？")
        self.assertIn("trip_date", page.context["missing_keys"])
        self.assertEqual(page.context["values"]["deadline"], "19:00:00")
        self.assertFalse(page.context["can_generate"])
        page = self.client.get(self.url)
        self.assertContains(page, "保留11月14日（周六），还是改成22号？")

        provider = Mock(return_value={"tool": "update_plan", "arguments": {"trip_date": "2026-11-22"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "message", message="改成11月22日当天")
        self.assertEqual(provider.call_args.kwargs["context"]["date_before_clarification"], "2026-11-14")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-22")
        self.assertEqual(page.context["values"]["deadline"], "19:00:00")

    def test_same_conversation_generates_a_multiday_route_after_lodging_is_supplied(self):
        page = self.client.get(self.url)
        self.assertContains(page, reverse("planning:multiday_create"))
        with self.provider("update_plan", {
            "trip_date": "2026-11-14", 'add_candidates': [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="周六带孩子去烈士公园")
        with self.provider("update_plan", {
            "departure_date": "2026-11-14", "return_date": "2026-11-22",
            "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "2000",
            "uncertain_fields": ["lodging_code"],
        }):
            page = self.post(page, "message", message="五一广场，早上7点，22号晚上10点前回去，预算2000")
        self.assertContains(page, "11月14日出发，11月22日返程")
        self.assertContains(page, "还需要住宿附近的地点")
        self.assertNotContains(page, "请重新确认待补条件")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-14")
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(page.context["values"]["deadline"], "22:00:00")
        self.assertEqual(page.context["values"]["budget_yuan"], "2000")
        self.assertFalse(page.context["can_generate"])
        refused = self.post(page, "generate")
        self.assertContains(refused, "还需要住宿附近的地点")
        self.assertFalse(MultiDayPlan.objects.exists())

        provider = Mock(return_value={"tool": "update_plan", "arguments": {"trip_date": "2026-11-14", "trip_mode": "single"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(refused, "message", message="那只规划11月14日当天")
        self.assertEqual(provider.call_args.kwargs["context"]["multiday"]["return_date"], "2026-11-22")
        self.assertTrue(page.context["can_generate"])

        with self.provider("update_plan", {
            "departure_date": "2026-11-14", "return_date": "2026-11-22",
            "lodging_code": "CS-REAL-01", "daily_depart": "10:00",
        }):
            page = self.post(page, "message", message="还是22号回来，住长沙世界之窗附近，每天10点走")
        self.assertTrue(page.context["can_generate"])
        self.assertContains(page, "2026-11-14 至 2026-11-22")
        self.assertContains(page, "10:00–18:00")
        self.assertNotContains(page, reverse("planning:multiday_create"))
        result = self.post(page, "generate")
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertRedirects(result, reverse("planning:multiday_detail", args=[plan.pk]))
        self.assertEqual(self.post(page, "generate").url, result.url)
        self.assertEqual(len(plan.days), 9)
        self.assertEqual(plan.days[1]["depart_sod"], 36000)
        self.assertEqual(plan.days[0]["destination_code"], "CS-REAL-01")
        self.assertEqual(plan.days[-1]["destination_code"], ORIGIN)
        self.assertFalse(Trip.objects.exists())

    def test_short_lodging_answer_receives_the_previous_assistant_question(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "trip_date": "2026-11-14", 'add_candidates': [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="周六想带孩子在长沙玩，帮我推荐景点")
        with self.provider("update_plan", {
            "departure_date": "2026-11-14", "return_date": "2026-11-22",
            "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
        }):
            page = self.post(page, "message", message="五一广场，7点出发，22号晚上十点前回来，预算10000")
        self.assertContains(page, "还需要住宿附近的地点")

        def answer_with_context(**kwargs):
            history = kwargs["context"].get("conversation", [])
            self.assertTrue(history, "The model needs the question that the user is answering.")
            self.assertEqual(history[-1]["role"], "assistant")
            self.assertIn("还需要住宿附近的地点", history[-1]["content"])
            self.assertEqual(kwargs["message"], "在五一广场附近")
            return {"tool": "update_plan", "arguments": {
                "departure_date": "2026-11-14", "return_date": "2026-11-22", "lodging_code": ORIGIN,
            }}

        with self.settings(ITINERARY_ASSISTANT_PROVIDER=answer_with_context):
            page = self.post(page, "message", message="在五一广场附近")
        self.assertTrue(page.context["can_generate"])
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        self.assertNotIn("还需要住宿附近的地点", page.context["chat_turns"][-1]["reply"])
        self.assertContains(page, "确认并生成路线")

    def test_natural_chat_reply_keeps_the_current_arrangements(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {"trip_date": "2026-11-14", "budget_yuan": "200"}):
            page = self.post(page, "message", message="周六玩，门票两百以内")
        values = dict(page.context["values"])
        with self.provider("chat", {"reply": "可以慢慢安排。你更喜欢逛展，还是到户外走走？"}):
            page = self.post(page, "message", message="我还没想好怎么玩")
        self.assertContains(page, "你更喜欢逛展，还是到户外走走？")
        self.assertEqual(page.context["values"], values)
        self.assertFalse(Trip.objects.exists())

    def test_no_reservation_preference_replaces_old_suggestions(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {"trip_date": "2026-11-12", 'add_candidates': list(ROUTE_TODAY)}):
            page = self.post(page, "message", message="你推荐这些景点")
        with self.provider("update_plan", {"reservation_preference": "not_required"}):
            page = self.post(page, "message", message="只安排不用预约的景点，其他不变")
        self.assertEqual(page.context["values"]["candidate_codes"], [ROUTE_TODAY[1]])
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-12")
        self.assertContains(page, "免预约")
        self.assertFalse(any(row["reservation"] == "required" for row in page.context["plan_card"]["places"]))

    def test_no_reservation_recommendations_can_be_selected_by_backend(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "departure_date": "2026-11-12", "return_date": "2026-11-14",
            "origin_code": ORIGIN, "lodging_code": ORIGIN,
            "depart": "07:00", "deadline": "22:00", "budget_yuan": "1000",
            "reservation_preference": "not_required",
        }):
            page = self.post(page, "message", message="帮我推荐不用预约的景点")
        self.assertTrue(page.context["can_generate"])
        self.assertIn(ROUTE_TODAY[1], page.context["values"]["recommended_codes"])
        self.assertNotIn(ROUTE_TODAY[0], page.context["values"]["recommended_codes"])

    def test_one_response_can_update_lodging_and_query_multiple_places(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "departure_date": "2026-11-12", "return_date": "2026-11-22",
            "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
            'add_candidates': [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="12号到22号去玩")
        with self.provider("batch", {"calls": [
            {"tool": "update_plan", "arguments": {
                "departure_date": "2026-11-12", "return_date": "2026-11-22",
                "lodging_code": ORIGIN, "reply": "住宿地记下了。",
            }},
            {"tool": "find_places", "arguments": {"query": ROUTE_TODAY[0]}},
            {"tool": "find_places", "arguments": {"query": ROUTE_TODAY[1]}},
        ]}):
            page = self.post(page, "message", message="住在五一广场附近，查一下这两处景点")
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        self.assertEqual(len(page.context["place_results"]), 2)
        self.assertTrue(page.context["can_generate"])

    def test_partial_chat_conditions_flow_through_multiday_generation_and_adoption(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "trip_date": "2026-11-12", 'add_candidates': [ROUTE_TODAY[1]],
            "reply": "明天可以去公园走走。你准备几点出发？",
        }):
            page = self.post(page, "message", message="明天我要出去玩，帮我安排景点")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-12")
        with self.provider("update_plan", {
            "return_date": "2026-11-22", "origin_code": ORIGIN,
            "budget_yuan": "10000", "depart": "07:00", "deadline": "22:00",
        }):
            page = self.post(page, "message", message="你来推荐景点，预算10000，早上七点出发，22号晚上十点前回来")
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-12")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertEqual(page.context["values"]["budget_yuan"], "10000")
        self.assertContains(page, "还需要住宿附近的地点")
        with self.provider("update_plan", {"lodging_code": ORIGIN, "reply": "好的，住在五一广场附近。"}):
            page = self.post(page, "message", message="在五一广场附近")
        self.assertTrue(page.context["can_generate"])
        response = self.post(page, "generate")
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertRedirects(response, reverse("planning:multiday_detail", args=[plan.pk]))
        self.assertEqual(len(plan.days), 11)
        self.assertEqual(plan.days[0]["depart_sod"], 25200)
        self.assertEqual(plan.days[-1]["deadline_sod"], 79200)
        self.assertRedirects(
            self.client.post(reverse("planning:multiday_adopt", args=[plan.pk])), response.url,
        )
        self.assertEqual(plan.daily_trips.count(), 11)

    def test_uncertain_multiday_departure_keeps_other_conditions_and_asks_for_the_date(self):
        page = self.client.get(self.url)
        with self.provider("chat", {"reply": "明天可以出游，接着告诉我时间和预算。"}):
            page = self.post(page, "message", message="明天想出去玩")
        with self.provider("update_plan", {
            "departure_date": "2026-11-22", "return_date": "2026-11-22",
            "uncertain_fields": ["trip_date"], "origin_code": ORIGIN,
            "budget_yuan": "10000", "depart": "07:00", "deadline": "22:00",
            'add_candidates': [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="你推荐，预算10000，7点走，22号晚上10点回")
        self.assertEqual(page.context["values"]["budget_yuan"], "10000")
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertEqual(page.context["multiday"]["departure_date"], "")
        self.assertFalse(page.context["can_generate"])
        self.assertIn("出发日期", page.context["chat_turns"][-1]["reply"])
        self.assertNotContains(page, "请核对出发日期和返程日期。")

    def test_multiday_draft_waits_for_lodging_then_generates_from_conversation(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", self.conditions(
            trip_date="2026-11-14", departure_date="2026-11-14", return_date="2026-11-16",
            confirm_reservations=[], add_must_visit=[], add_candidates=[ROUTE_TODAY[1]],
        )):
            page = self.post(page, "message", message="14号到16号出游")
        self.assertFalse(page.context["can_generate"])
        result = self.post(page, "generate")
        self.assertIn("住宿", result.context["error"])
        self.assertFalse(MultiDayPlan.objects.exists())
        with self.provider("update_plan", {"lodging_code": "CS-REAL-01"}):
            page = self.post(result, "message", message="住世界之窗附近")
        preview = self.post(page, "generate")
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertRedirects(preview, reverse("planning:multiday_detail", args=[plan.pk]))
        self.assertEqual(len(plan.days), 3)

    def test_explicit_single_day_mode_clears_old_range_and_dated_bookings(self):
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "departure_date": "2026-11-12", "return_date": "2026-11-22", "origin_code": ORIGIN,
            "lodging_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
            'add_candidates': list(ROUTE_TODAY), 'confirm_reservations': [f"2026-11-13 {ROUTE_TODAY[0]}"],
        }):
            page = self.post(page, "message", message="12号出发22号回来，住五一广场附近")
        with self.provider("update_plan", {
            "trip_mode": "single", "departure_date": "2026-12-03", "budget_yuan": "200",
            "reply": "改成12月3号一天，预算200元。",
        }):
            page = self.post(page, "message", message="改成12月3号出发，只玩一天，预算200元")
        self.assertIsNone(page.context["multiday"])
        self.assertEqual(page.context["values"]["trip_date"], "2026-12-03")
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        self.assertFalse(page.context["values"].get("reservation_codes"))
        self.assertEqual(page.context["values"]["depart"], "07:00:00")

    def test_revise_keeps_current_conditions_and_plan_until_adopt(self):
        trip = self.create_and_adopt()
        old_condition, old_plan, old_revision = trip.current_condition_id, trip.adopted_plan_id, trip.revision
        page = self.client.get(reverse("planning:assistant_trip", args=[trip.pk]))
        with self.provider("update_plan", {"budget_yuan": "0", "trip_date": "2026-11-07"}):
            page = self.post(page, "message", message="改到下周六，门票预算0元")
        self.assertEqual(page.context["values"]["reservation_codes"], [])
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        with self.provider("update_plan", {'confirm_reservations': [ROUTE_TODAY[0]]}):
            page = self.post(page, "message", message="美术馆已预约")
        preview = self.post(page, "generate")
        self.assertEqual(preview.status_code, 302, getattr(preview, "context", None))
        trip.refresh_from_db()
        self.assertEqual((trip.current_condition_id, trip.adopted_plan_id, trip.revision),
                         (old_condition, old_plan, old_revision))
        self.assertTrue(trip.is_startable())
        page = self.client.get(preview.url)
        self.assertContains(page, "和已采用的路线比较")
        self.assertContains(page, "使用这条路线")
        self.assertEqual(self.client.get(page.context["map_panel"]["data_url"]).status_code, 200)
        adoption = {"preview_key": page.context["staged_key"]}
        self.assertEqual(self.client.post(preview.url, adoption).status_code, 302)
        self.assertEqual(self.client.post(preview.url, adoption).status_code, 302)
        trip.refresh_from_db()
        self.assertNotEqual(trip.adopted_plan_id, old_plan)
        self.assertEqual(trip.current_condition.budget_cents, 0)
        self.assertEqual(trip.trip_date, date(2026, 11, 7))
        self.assertEqual(trip.adopted_plan.condition_version_id, trip.current_condition_id)
        self.assertEqual(trip.plans.filter(kind="adopted").count(), 2)

    def test_multiday_child_keeps_date_and_accepts_other_chat_changes(self):
        trip = self.create_and_adopt()
        origin = Place.objects.get(code=ORIGIN)
        trip.multiday = MultiDayPlan.objects.create(owner=self.user, name="跨日规划", start_date=trip.trip_date,
            end_date="2026-11-01", origin=origin, lodging=origin, budget_cents=10000,
            conditions={}, days=[], catalog_revision=1)
        trip.save(update_fields=["multiday"])
        page = self.client.get(reverse("planning:assistant_trip", args=[trip.pk]))
        for tool, arguments, message in (
            ("update_plan", {"trip_date": "2026-11-07", "budget_yuan": "150"}, "改到11月7日，预算150元"),
            ("update_plan", {"trip_date": "2026-11-07"}, "改到11月7日"),
            ("update_plan", {"departure_date": "2026-11-07", "return_date": "2026-11-08",
                                          "budget_yuan": "200"}, "改成11月7日到8日跨日游，预算200元"),
        ):
            with self.provider(tool, arguments):
                page = self.post(page, "message", message=message)
            self.assertContains(page, "不能单独改期")
            self.assertEqual(page.context["values"]["trip_date"], str(trip.trip_date))
            self.assertFalse(self.client.session[f"itinerary_assistant_{trip.pk}"].get("multiday"))
        self.assertEqual(page.context["values"]["budget_yuan"], "200")
        with self.provider("update_plan", {'replace_candidates': [ROUTE_TODAY[1]], 'remove_must_visit': [ROUTE_TODAY[0]]}):
            page = self.post(page, "message", message="只去烈士公园，不设必去")
        self.assertEqual(page.context["values"]["candidate_codes"], [ROUTE_TODAY[1]])
        self.assertEqual(page.context["values"].get("must_visit_codes", []), [])
        self.assertEqual(page.context["values"]["trip_date"], str(trip.trip_date))

    def test_multiday_child_rejects_a_different_date_at_generation_boundary(self):
        from .assistant_plans import stage_preview
        trip = self.create_and_adopt()
        origin = Place.objects.get(code=ORIGIN)
        trip.multiday = MultiDayPlan.objects.create(owner=self.user, name="跨日规划", start_date=trip.trip_date,
            end_date="2026-11-01", origin=origin, lodging=origin, budget_cents=10000,
            conditions={}, days=[], catalog_revision=1)
        trip.save(update_fields=["multiday"])
        with self.assertRaisesMessage(InvalidInput, "不能单独改期"):
            stage_preview(trip=trip, values=self.form_conditions(trip_date="2026-11-07"),
                          key="guard", assisted=True, revision=trip.revision)

    def test_t22_child_lock_preserves_other_edits_and_query_reply_in_json_and_prg(self):
        from .assistant_turn import CHILD_DATE_NOTICE
        trip = self.create_and_adopt()
        origin = Place.objects.get(code=ORIGIN)
        trip.multiday = MultiDayPlan.objects.create(owner=self.user, name="日期锁回归",
            start_date=trip.trip_date, end_date="2026-11-01", origin=origin, lodging=origin,
            budget_cents=10000, conditions={}, days=[], catalog_revision=1)
        trip.save(update_fields=["multiday"])
        url = reverse("planning:assistant_trip", args=[trip.pk])
        for asynchronous in (False, True):
            page = self.client.get(url)
            with self.provider("batch", {"calls": [
                {"tool": "update_plan", "arguments": {"departure_date": "2026-11-07",
                    "return_date": "2026-11-08", "trip_mode": "multiday", "lodging_code": ORIGIN,
                    "daily_depart": "08:00", "daily_deadline": "19:00", "budget_yuan": "200",
                    "uncertain_fields": ["trip_date", "daily_depart"], "reply": "已经成功改期"}},
                {"tool": "chat", "arguments": {"reply": "参观请带好证件"}},
            ]}):
                response = self.client.post(url, {"action": "message", "request_key": page.context["form_key"],
                    "draft_version": page.context["draft_version"], "message": "改成跨日且预算200"},
                    **({"HTTP_ACCEPT": "application/json"} if asynchronous else {}))
            self.assertEqual(response.status_code, 200 if asynchronous else 302)
            fresh = self.client.get(url)
            reply = fresh.context["chat_turns"][-1]["reply"]
            self.assertEqual(reply.count(CHILD_DATE_NOTICE), 1)
            self.assertNotIn("已经成功改期", reply)
            self.assertIn("参观请带好证件", reply)
            self.assertEqual(fresh.context["values"]["trip_date"], str(trip.trip_date))
            self.assertEqual(fresh.context["values"]["budget_yuan"], "200")
            state = self.client.session[f"itinerary_assistant_{trip.pk}"]
            self.assertFalse(state.get("multiday"))
            self.assertFalse(state["draft"]["uncertain_fields"])
            if asynchronous:
                self.assertIn(CHILD_DATE_NOTICE, response.json()["transcript_html"])

    def test_catalog_lookup_and_owner_scoped_trip_lookup(self):
        page = self.client.get(self.url)
        place = Place.objects.get(code=ROUTE_TODAY[0])
        with self.provider("find_places", {"query": place.name, "trip_date": "2026-10-31"}):
            page = self.post(page, "message", message="门票多少？周六开吗？")
        self.assertContains(page, place.name)
        self.assertEqual(page.context["place_results"][0]["ticket"], place.latest_version().ticket_cents)
        other = self.User.objects.create_user(username="assistant-foreign-owner")
        foreign = Trip.objects.create(owner=other, name="仅他人可见", trip_date="2026-10-31")
        own = Trip.objects.create(owner=self.user, name="自己的路线", trip_date="2026-10-31")
        with self.provider("find_trips", {}):
            page = self.post(page, "message", message="看我的行程")
        self.assertContains(page, own.name)
        self.assertNotContains(page, foreign.name)
        for name in ("assistant_trip", "assistant_preview", "assistant_map"):
            self.assertEqual(self.client.get(reverse("planning:" + name, args=[foreign.pk])).status_code, 404)

    def test_adjustment_and_publish_prepare_existing_actions(self):
        trip = self.create_and_adopt()
        page = self.client.get(reverse("planning:assistant_trip", args=[trip.pk]))
        with self.provider("open_publish_preview", {}):
            page = self.post(page, "message", message="分享这条路线")
        self.assertContains(page, "打开发布预览")
        refreshed = self.client.get(page.request["PATH_INFO"])
        self.assertEqual(refreshed.context["next_url"], page.context["next_url"])
        self.assertEqual(refreshed.context["next_label"], "打开发布预览")
        self.assertEqual(self.client.get(page.context["next_url"]).status_code, 200)
        self.assertFalse(PublicRoute.objects.exists())
        self.assertEqual(self.client.post(reverse("execution:start", args=[trip.pk]), {
            "expected_revision": trip.revision, "request_key": "assistant-test-start",
        }).status_code, 302)
        trip.refresh_from_db()
        revision = trip.revision
        page = self.client.get(reverse("planning:assistant_trip", args=[trip.pk]))
        with self.provider("adjust_remaining", {"location_code": ORIGIN, "adjust_time": "10:00"}):
            page = self.post(page, "message", message="现在10点，我在起点")
        self.assertContains(page, "核对当前位置和时间")
        self.assertContains(page, 'name="adjust_time" step="1" value="10:00"')
        trip.refresh_from_db()
        self.assertEqual(trip.revision, revision)
        self.assertFalse(trip.visits.exists())

    def assert_fallback(self, page, *urls):
        self.assertContains(page, "助手暂不可用")
        self.assertContains(page, 'aria-labelledby="assistant-fallback-title"')
        for url in urls:
            self.assertContains(page, f'href="{url}"')
        for stale in ("手动条件", "手动填写条件", "用本地算法规划"):
            self.assertNotContains(page, stale)

    @override_settings(ITINERARY_ASSISTANT_PROVIDER=None)
    def test_unavailable_provider_offers_existing_planning_entries(self):
        urls = (reverse("planning:guided_plan"), reverse("planning:multiday_create"))
        page = self.client.get(self.url)
        self.assert_fallback(page, *urls)
        page = self.post(page, "message", message="我想周六去长沙")
        self.assert_fallback(page, *urls)
        self.assertFalse(page.context["values"])
        self.assertFalse(Trip.objects.exists())

    def test_runtime_unavailable_offers_fallback_even_when_provider_is_configured(self):
        from .assistant_tools import AssistantUnavailable
        provider = Mock(side_effect=AssistantUnavailable)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.get(self.url)
            page = self.post(page, "message", message="我想周六去长沙")
        self.assertTrue(page.context["provider_available"])
        self.assert_fallback(page, reverse("planning:guided_plan"), reverse("planning:multiday_create"))
        self.assertFalse(Trip.objects.exists())

    def test_existing_trip_fallback_respects_editability_and_plan(self):
        trip = self.create_and_adopt()
        url = reverse("planning:assistant_trip", args=[trip.pk])
        from .assistant_tools import AssistantUnavailable
        for runtime in (False, True):
            provider = Mock(side_effect=AssistantUnavailable) if runtime else None
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                for status in ("not_started", "in_progress", "finished"):
                    trip.status = status
                    trip.save(update_fields=["status"])
                    page = self.client.get(url)
                    if runtime:
                        page = self.post(page, "message", message="调整这次行程")
                    if status == "not_started":
                        self.assert_fallback(page, reverse("planning:guided_edit", args=[trip.pk]),
                                             reverse("planning:multiday_create"))
                    else:
                        self.assert_fallback(page, reverse("execution:detail", args=[trip.pk]))
                        self.assertNotContains(page, '编辑当前行程条件')
                        self.assertNotContains(page, '新建跨日规划')

    def test_multiday_and_unadopted_trip_fallback_returns_to_current_result(self):
        origin = Place.objects.get(code=ORIGIN)
        plan = MultiDayPlan.objects.create(owner=self.user, name="跨日规划", start_date="2026-11-28",
            end_date="2026-11-29", origin=origin, lodging=origin, budget_cents=10000,
            conditions={}, days=[], catalog_revision=1)
        trip = Trip.objects.create(owner=self.user, name="跨日子行程", trip_date="2026-11-28", multiday=plan)
        url = reverse("planning:assistant_trip", args=[trip.pk])
        from .assistant_tools import AssistantUnavailable
        for runtime in (False, True):
            provider = Mock(side_effect=AssistantUnavailable) if runtime else None
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                for status in ("not_started", "finished"):
                    trip.status = status
                    trip.save(update_fields=["status"])
                    page = self.client.get(url)
                    if runtime:
                        page = self.post(page, "message", message="看看这次行程")
                    self.assert_fallback(page, reverse("planning:guided_result", args=[trip.pk]))
                    self.assertNotContains(page, f'href="{reverse("planning:guided_edit", args=[trip.pk])}"')
                    self.assertContains(page, "编辑当前行程条件" if status == "not_started" else "返回当前行程")

    def test_manual_panel_is_absent_even_through_legacy_local_entry(self):
        with self.provider("update_plan", {}):
            for url in (self.url + "?local=1", self.url):
                page = self.client.get(url)
                self.assertContains(page, "发送给助手")
                self.assertNotContains(page, 'id="assistant-conditions"')
                self.assertNotContains(page, 'data-assistant-form')
                self.assertNotContains(page, "手动填写条件")
                self.assertNotContains(page, 'name="condition_form"')
                self.assertNotContains(page, 'name="multiday_form"')

    def test_restart_clears_new_conversation_without_changing_a_saved_trip(self):
        trip = self.create_and_adopt()
        revision = trip.revision
        provider = Mock(return_value={"tool": "update_plan", "arguments": {"trip_date": "2026-11-14"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.client.get(self.url)
            page = self.post(page, "message", message="周六带孩子去玩")
            self.assertContains(page, "重新开始")
            self.assertRedirects(self.post(page, "reset"), self.url)

            page = self.client.get(self.url)
            self.assertEqual(page.context["values"], {})
            self.assertEqual(page.context["chat_turns"], [])
            self.assertContains(page, "data-assistant-welcome")
            self.assertNotContains(page, "重新开始")
            saved_page = self.client.get(reverse("planning:assistant_trip", args=[trip.pk]))
            self.assertNotContains(saved_page, "重新开始")

        self.assertEqual(provider.call_count, 1)
        trip.refresh_from_db()
        self.assertEqual(trip.revision, revision)
        self.assertIsNotNone(trip.adopted_plan_id)

    def test_assistant_explains_reservations_and_waits_for_a_required_stop(self):
        required_code, optional_code = ROUTE_TODAY
        required = Place.objects.get(code=required_code)
        optional = Place.objects.get(code=optional_code)
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00",
            "budget_yuan": "100", 'add_candidates': list(ROUTE_TODAY), 'add_must_visit': [required_code],
        }):
            page = self.post(page, "message", message="周六一日游，美术馆必去")
        self.assertContains(page, required.name + "需预约，目前尚未确认")
        self.assertContains(page, "需预约 · 尚未确认")
        self.assertContains(page, "去官网预约")
        self.assertContains(page, "在湖南美术馆官网选择展览和参观日期")
        self.assertContains(page, "无需预约")
        self.assertFalse(page.context["can_generate"])
        page = self.post(page, "generate")
        self.assertContains(page, "请先确认预约")
        self.assertFalse(Trip.objects.exists())

        optional.versions.filter(pk=optional.latest_version().pk).update(requires_reservation_status="unknown")
        with self.provider("update_plan", {'confirm_reservations': [required_code]}):
            page = self.post(page, "message", message="我已经预约好了湖南美术馆")
        self.assertContains(page, "已确认预约")
        self.assertContains(page, optional.name + "的预约要求待核实")
        self.assertNotContains(page, "去官网预约")
        self.assertContains(page, "也可以先用其他景点生成路线")
        self.assertTrue(page.context["can_generate"])

    def test_all_booked_confirms_only_known_required_places_in_the_current_draft(self):
        required, no_reservation = ROUTE_TODAY
        page = self.client.get(self.url)
        with self.provider("update_plan", {
            "trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00",
            "budget_yuan": "100", 'add_candidates': list(ROUTE_TODAY),
        }):
            page = self.post(page, "message", message="帮我安排这两处景点")
        with self.provider("update_plan", {"uncertain_fields": ["reservation_codes"], 'confirm_reservations': [required]}):
            page = self.post(page, "message", message="我可能预约过")
        self.assertNotContains(page, "请重新确认待补条件")
        self.assertFalse(page.context["values"].get("reservation_codes"))

        provider = Mock(return_value={"tool": "update_plan", "arguments": {'confirm_reservations': [required]}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "message", message="都预约了。")
        provider.assert_called_once()
        self.assertEqual(page.context["values"]["reservation_codes"], [required])
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        self.assertContains(page, "已确认预约")
        self.assertContains(page, "无需预约")
        self.assertTrue(page.context["can_generate"])
        self.assertFalse(Trip.objects.exists())

        Place.objects.get(code=no_reservation).versions.update(requires_reservation_status="unknown")
        with self.provider("update_plan", {'confirm_reservations': [required]}):
            page = self.post(page, "message", message="都预约了")
        self.assertEqual(page.context["values"]["reservation_codes"], [required])
        self.assertContains(page, "预约要求待核实")

    def test_single_day_colloquial_confirmation_and_denials_match_saved_route(self):
        required = ["CS-REAL-04", "CS-REAL-22"]
        cases = [(phrase, required) for phrase in (
            "全部都预约了", "都预约了", "已经全部约好了", "都约好了", "那两个都预约了",
        )] + [("湖南省地质博物馆已经预约了", [required[1]]),
              ("都没预约", []), ("还没预约", []), ("不需要预约的", [])]
        for phrase, expected in cases:
            with self.subTest(phrase=phrase):
                page = self.client.get(self.url)
                self.post(page, "reset")
                with self.provider("update_plan", {
                    "trip_date": "2026-11-28", "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                    "budget_yuan": "4000", 'add_candidates': [*required, "CS-REAL-10"],
                }):
                    page = self.post(self.client.get(self.url), "message", message="推荐周六的景点")
                self.assertContains(page, "湖南省博物馆、湖南省地质博物馆需预约，目前尚未确认")
                proposal = {"confirm_reservations": expected} if expected else {"uncertain_fields": ["reservation_codes"]}
                with self.provider("update_plan", proposal):
                    page = self.post(page, "message", message=phrase)
                self.assertEqual(page.context["values"].get("reservation_codes", []), expected)
                self.assertEqual("已确认预约" in page.context["chat_turns"][-1]["reply"], bool(expected))
                if phrase == "那两个都预约了":
                    refreshed = self.client.get(self.url)
                    result = self.post(refreshed, "generate")
                    self.assertEqual(result.status_code, 302)
                    route = self.client.get(result.url)
                    self.assertEqual(route.context["trip"].current_condition.reserved_codes, required)
                    self.assertTrue(set(required) <= set(route.context["display_order"]))


class AssistantBrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    def test_fallback_links_on_desktop_and_mobile(self):
        from .assistant_tools import AssistantUnavailable
        script = Path(__file__).with_name("assistant_browser.cjs")
        for runtime in (False, True):
            provider = Mock(side_effect=AssistantUnavailable) if runtime else None
            for width in (1440, 390):
                with self.subTest(runtime=runtime, width=width), self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                    run = subprocess.run(
                        ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD,
                         str(width), "runtime-fallback" if runtime else "fallback"],
                        capture_output=True, text=True, encoding="utf-8", timeout=75,
                    )
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertFalse(Trip.objects.filter(owner=self.user).exists())

    def test_multiday_booking_confirmation_on_desktop_and_mobile(self):
        museum, geology = "CS-REAL-04", "CS-REAL-22"
        script = Path(__file__).with_name("assistant_browser.cjs")
        for width in (1440, 390):
            with self.subTest(width=width):
                provider = Mock(side_effect=[
                    {"tool": "update_plan", "arguments": {"trip_date": "2026-11-28", 'add_candidates': [geology]}},
                    {"tool": "update_plan", "arguments": {"return_date": "2026-11-29", "origin_code": ORIGIN,
                        "depart": "07:00", "deadline": "22:00", "budget_yuan": "4000",
                        'add_candidates': ["CS-REAL-10", museum, geology]}},
                    {"tool": "update_plan", "arguments": {"lodging_code": ORIGIN}},
                    {"tool": "update_plan", "arguments": {'confirm_reservations': [museum, geology]}},
                    {"tool": "update_plan", "arguments": {'confirm_reservations': [
                        f"2026-11-28 {museum}", f"2026-11-29 {geology}",
                    ]}},
                    {"tool": "update_plan", "arguments": {'confirm_reservations': [
                        f"2026-11-28 {museum}", f"2026-11-29 {geology}",
                    ]}},
                    {"tool": "chat", "arguments": {"reply": "好的，条件都已核对完毕。"}},
                ])
                with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                    run = subprocess.run(
                        ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD, str(width)],
                        capture_output=True, text=True, encoding="utf-8", timeout=75,
                    )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(provider.call_count, 7)
                reconfirm_context = provider.call_args_list[5].kwargs["context"]
                self.assertEqual(reconfirm_context["multiday"]["reservation_lines"], [f"2026-11-28 {museum}"])
                plan = MultiDayPlan.objects.filter(owner=self.user).latest("pk")
                self.assertIn(museum, plan.days[0]["reservations"])
                self.assertIn(geology, plan.days[1]["reservations"])

    def test_single_day_direct_edits_and_adoption_on_desktop_and_mobile(self):
        zoo = "CS-REAL-10"
        script = Path(__file__).with_name("assistant_browser.cjs")
        for width in (1440, 390):
            with self.subTest(width=width):
                provider = Mock(side_effect=[
                    {"tool": "update_plan", "arguments": {"trip_date": "2026-10-31"}},
                    {"tool": "update_plan", "arguments": {
                        "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                        'add_candidates': [*ROUTE_TODAY, zoo], "seed_order": [*ROUTE_TODAY, zoo],
                    }},
                    {"tool": "chat", "arguments": {"reply": "最新条件已核对，可以生成路线。"}},
                ])
                with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                    run = subprocess.run(
                        ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD,
                         str(width), "single-direct"],
                        capture_output=True, text=True, encoding="utf-8", timeout=75,
                    )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(provider.call_count, 3)
                synced = provider.call_args_list[2].kwargs["context"]["conditions"]
                self.assertEqual(synced["candidate_codes"], list(ROUTE_TODAY))
                self.assertEqual(synced["excluded_codes"], [zoo])
                self.assertEqual(synced["must_visit_codes"], [ROUTE_TODAY[1]])
                self.assertEqual(synced["reservation_codes"], [ROUTE_TODAY[0]])
                trip = Trip.objects.filter(owner=self.user).latest("pk")
                self.assertIsNotNone(trip.adopted_plan_id)
                self.assertEqual(trip.current_condition.candidate_codes, list(ROUTE_TODAY))
                self.assertEqual(trip.current_condition.must_visit_codes, [ROUTE_TODAY[1]])
                self.assertEqual(trip.current_condition.reserved_codes, [ROUTE_TODAY[0]])

    def test_mobile_assistant_from_home_to_adoption(self):
        provider = Mock(side_effect=[
            {"tool": "update_plan", "arguments": {"trip_date": "2026-10-31"}},
            {"tool": "update_plan", "arguments": {
                "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                'add_candidates': list(ROUTE_TODAY), "seed_order": list(ROUTE_TODAY),
            }},
            {"tool": "update_plan", "arguments": {'confirm_reservations': [ROUTE_TODAY[0]]}},
        ])
        script = Path(__file__).with_name("assistant_browser.cjs")
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            run = subprocess.run(
                ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD],
                capture_output=True, text=True, encoding="utf-8", timeout=75,
            )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(provider.call_count, 3)
        trip = Trip.objects.get(owner=self.user)
        self.assertIsNotNone(trip.adopted_plan_id)
        self.assertEqual(trip.current_condition.reserved_codes, [ROUTE_TODAY[0]])
        self.assertEqual(trip.current_condition.candidate_codes, list(ROUTE_TODAY))


class SingleArbiterJourneyTests(V8ImportedCatalogMixin, TestCase):
    def send_model(self, *args, **kwargs):
        return DeepSeekAssistantTests.send_model(self, *args, **kwargs)

    def test_exclusions_accumulate_until_accepted_selection_restores_them(self):
        page = self.send_model(self.draft(), "不去长沙生态动物园", [
            ("update_plan", {'exclude_places': ["CS-REAL-10"]})])
        page = self.send_model(page, "也不去长沙世界之窗，预算改成200元", [
            ("update_plan", {'exclude_places': ["CS-REAL-01"], "budget_yuan": "200",
                'add_candidates': ["CS-REAL-01"]})])
        self.assertEqual(page.context["values"]["excluded_codes"], ["CS-REAL-10", "CS-REAL-01"])
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-04"])
        page = self.send_model(page, "还是把长沙生态动物园加入候选", [
            ("update_plan", {'add_candidates': ["CS-REAL-10"]})])
        self.assertEqual(page.context["values"]["excluded_codes"], ["CS-REAL-01"])
        self.assertIn("CS-REAL-10", page.context["values"]["candidate_codes"])

    def test_queries_and_recommendations_do_not_restore_excluded_places(self):
        page = self.send_model(self.draft(), "不去长沙生态动物园", [
            ("update_plan", {'exclude_places': ["CS-REAL-10"]})])
        page = self.send_model(page, "查长沙生态动物园门票", [("find_places", {"query": "CS-REAL-10"})])
        self.assertTrue(page.context["place_results"])
        self.assertNotIn("CS-REAL-10", page.context["values"]["candidate_codes"])
        self.assertIn("CS-REAL-10", page.context["values"]["excluded_codes"])
        for message, arguments in (
            ("长沙生态动物园不去，其他推荐", {"recommendation_action": "recommend",
                'add_candidates': ["CS-REAL-04", "CS-REAL-10"], 'exclude_places': []}),
            ("换一批推荐", {"recommendation_action": "replace", 'exclude_places': []}),
        ):
            page = self.send_model(page, message, [("update_plan", arguments)])
            self.assertNotIn("CS-REAL-10", page.context["values"]["candidate_codes"])
            self.assertIn("CS-REAL-10", page.context["values"]["excluded_codes"])
        page = self.send_model(page, "长沙生态动物园必去", [
            ("update_plan", {'add_must_visit': ["CS-REAL-10"]})])
        self.assertIn("CS-REAL-10", page.context["values"]["candidate_codes"])
        self.assertIn("CS-REAL-10", page.context["values"]["must_visit_codes"])
        self.assertNotIn("CS-REAL-10", page.context["values"].get("excluded_codes", []))

    def test_incremental_recommendation_and_replacement_preserve_required_and_exclusions(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "28号去湖南省博物馆和长沙世界之窗，博物馆必去，不去动物园，门票预算220元", [
                ("update_plan", {"trip_date": "2026-11-28", "budget_yuan": "220",
                    'add_candidates': ["CS-REAL-04", "CS-REAL-01"], 'add_must_visit': ["CS-REAL-04"],
                    'exclude_places': ["CS-REAL-10"]})])
        original = set(page.context["values"]["candidate_codes"])
        page = self.send_model(page, "其他你来推荐", [("update_plan", {"recommendation_action": "recommend",
            'add_candidates': [], 'add_must_visit': []})])
        supplemented = set(page.context["values"]["candidate_codes"])
        self.assertTrue(original < supplemented)
        page = self.send_model(page, "换一批推荐", [("update_plan", {"recommendation_action": "replace",
            'add_candidates': [], 'add_must_visit': []})])
        values = page.context["values"]
        self.assertEqual(values["must_visit_codes"], ["CS-REAL-04"])
        self.assertIn("CS-REAL-04", values["candidate_codes"])
        self.assertFalse((supplemented - {"CS-REAL-04"}) & set(values["candidate_codes"]))
        self.assertEqual(values["excluded_codes"], ["CS-REAL-10"])

    def test_cancel_multiday_undated_booking_keeps_other_bookings_and_generation_blocked(self):
        page = self.send_model(self.draft(), "加入湖南省地质博物馆，两个博物馆必去", [
            ("update_plan", {'add_candidates': ["CS-REAL-04", "CS-REAL-22"],
                'add_must_visit': ["CS-REAL-04", "CS-REAL-22"]})])
        page = self.send_model(page, "全部都预约了", [("update_plan", {'confirm_reservations': ["CS-REAL-04", "CS-REAL-22"]})])
        self.assertContains(page, "已预约 · 日期待确认", count=2)
        page = self.send_model(page, "取消湖南省博物馆的预约", [
            ("update_plan", {"cancel_reservations": ["CS-REAL-04"]})])
        self.assertEqual(page.context["multiday"].get("undated_reservation_codes"), ["CS-REAL-22"])
        rows = {row["place"].code: row for row in page.context["plan_card"]["places"]}
        self.assertFalse(rows["CS-REAL-04"]["booking_date_pending"])
        self.assertTrue(rows["CS-REAL-22"]["booking_date_pending"])
        self.assertFalse(page.context["can_generate"])
        page = self.send_model(page, "湖南省博物馆预约在28号，湖南省地质博物馆预约在29号", [
            ("update_plan", {'confirm_reservations': [
                "2026-11-28 CS-REAL-04", "2026-11-29 CS-REAL-22"]})])
        page = self.send_model(page, "取消湖南省博物馆的预约", [
            ("update_plan", {"cancel_reservations": ["CS-REAL-04"]})])
        self.assertEqual(page.context["multiday"].get("reservation_lines"), ["2026-11-29 CS-REAL-22"])
        self.assertFalse(page.context["multiday"].get("undated_reservation_codes"))
        self.assertFalse(page.context["can_generate"])
        refused = self.client.post(reverse("planning:assistant"), {
            "action": "generate", "request_key": page.context["form_key"],
            "draft_version": page.context["draft_version"]}, follow=True)
        self.assertContains(refused, "湖南省博物馆")
        self.assertFalse(MultiDayPlan.objects.exists())

    def test_recommendations_respect_closed_days_and_remaining_budget(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "30号去湖南烈士公园，喜欢历史，预算100元，其他推荐", [
                ("update_plan", {"trip_date": "2026-11-30", 'add_candidates': ["CS-REAL-32"],
                    "interest_tags": ["历史"], "budget_yuan": "100", "recommendation_action": "recommend"})])
        self.assertNotIn("CS-REAL-04", page.context["values"]["candidate_codes"])
        self.assertNotIn("CS-REAL-21", page.context["values"]["candidate_codes"])
        self.assertIn("CS-REAL-08", page.context["values"]["recommended_codes"])
        page = self.send_model(page, "28号去长沙世界之窗，其他先清空，预算220元，喜欢古镇文化，只要免预约", [
            ("update_plan", {"trip_date": "2026-11-28", 'replace_candidates': ["CS-REAL-01"],
                "interest_tags": ["古镇文化"], "budget_yuan": "220", "reservation_preference": "not_required"})])
        page = self.send_model(page, "其他你来推荐", [("update_plan", {"recommendation_action": "recommend"})])
        values = page.context["values"]
        self.assertIn("CS-REAL-01", values["candidate_codes"])
        self.assertIn("CS-REAL-08", values["candidate_codes"])
        self.assertIn("CS-REAL-10", values["candidate_codes"])
        self.assertTrue(all(row["reservation"] == "not_required" for row in page.context["plan_card"]["places"]))
        self.assertLessEqual(sum(row["ticket"] for row in page.context["plan_card"]["places"]
                                 if row["recommended"]), 22000)

    def test_recommendations_obey_catalog_filters_and_accepted_selections_report_conflicts(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "30号去湖南烈士公园，预算100元", [
            ("update_plan", {"trip_date": "2026-11-30", 'add_candidates': ["CS-REAL-32"], "budget_yuan": "100"})])
        page = self.send_model(page, "其他你来推荐", [("update_plan", {"recommendation_action": "recommend"})])
        self.assertNotIn("CS-REAL-04", page.context["values"]["candidate_codes"])
        self.assertNotIn("CS-REAL-01", page.context["values"]["candidate_codes"])
        self.assertIn("CS-REAL-32", page.context["values"]["candidate_codes"])
        page = self.send_model(page, "不要动物园省博和世界之窗必去其他你来推荐", [("update_plan", {
            "recommendation_action": "recommend", "add_must_visit": ["CS-REAL-04", "CS-REAL-01"]})])
        for code in ("CS-REAL-04", "CS-REAL-01"):
            self.assertIn(code, page.context["values"]["candidate_codes"])
            self.assertIn(code, page.context["values"]["must_visit_codes"])
            self.assertNotIn(code, page.context["values"]["recommended_codes"])
        reply = page.context["chat_turns"][-1]["reply"]
        self.assertIn("闭馆", reply)
        self.assertIn("预算", reply)

    def draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "28号到30号，从五一广场出发并住宿，早上7点出发22点返回，门票预算100元，想去博物馆和动物园", [
                ("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                 "origin_code": ORIGIN, "lodging_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                 "budget_yuan": "100", 'add_candidates': ["CS-REAL-04", "CS-REAL-10"]})])

    def test_colloquial_edits_and_return_date_persist(self):
        page = self.send_model(self.draft(), "动物园就算了，烈士公园走起，30号回到", [
            ("update_plan", {'add_candidates': ["CS-REAL-04", "CS-REAL-32"],
             'exclude_places': ["CS-REAL-10"], "return_date": "2026-11-30"})])
        self.assertEqual(page.context["values"]["candidate_codes"], ["CS-REAL-04", "CS-REAL-32"])
        self.assertEqual(page.context["values"]["excluded_codes"], ["CS-REAL-10"])

    def test_negative_and_tentative_booking_stay_pending_then_short_date_confirms(self):
        page = self.draft()
        page = self.send_model(page, "湖南省博物馆已预约", [
            ("update_plan", {"confirm_reservations": ["CS-REAL-04"]})])
        for message in ("博物馆不是29号", "博物馆29号可能能约上"):
            page = self.send_model(page, message, [("update_plan", {
                "uncertain_fields": ["reservation_lines"]})])
            stored = self.client.session["itinerary_assistant_new"]["draft"]
            self.assertEqual(stored["reservations"], [{"code": "CS-REAL-04", "day": None}])
            self.assertEqual(stored["pending_question"], {"slot": "reservations", "place_codes": ["CS-REAL-04"]})
            self.assertIn("预约日期", page.context["chat_turns"][-1]["reply"])
        page = self.send_model(page, "28号", [("update_plan", {
            "confirm_reservations": ["2026-11-28 CS-REAL-04"]})])
        self.assertEqual(page.context["multiday"]["reservation_lines"], ["2026-11-28 CS-REAL-04"])
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-28")

    def test_query_date_preserves_departure_and_confirmed_booking(self):
        page = self.send_model(self.draft(), "博物馆28号已预约", [("update_plan", {
            "confirm_reservations": ["2026-11-28 CS-REAL-04"]})])
        page = self.send_model(page, "顺便查29号动物园门票，预算不变", [
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-29"})])
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-28")
        self.assertEqual(page.context["multiday"]["reservation_lines"], ["2026-11-28 CS-REAL-04"])
        self.assertIn("长沙生态动物园", page.context["chat_turns"][-1]["reply"])

    def test_single_day_query_keeps_the_original_day_booking(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号去博物馆，已预约", [
            ("update_plan", {"trip_date": "2026-11-28", "add_candidates": ["CS-REAL-04"],
                           "confirm_reservations": ["CS-REAL-04"]})])
        page = self.send_model(page, "顺便查29号动物园门票，预算不变", [
            ("find_places", {"query": "CS-REAL-10", "trip_date": "2026-11-29"})])
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-28")
        self.assertEqual(page.context["values"]["reservation_codes"], ["CS-REAL-04"])

    def test_lodging_short_answer_uses_saved_question_even_if_reply_wording_changes(self):
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号到30号出游", [
            ("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                                         "depart": "07:00", "deadline": "22:00"})])
        session = self.client.session
        session["itinerary_assistant_new"]["chat_turns"][-1]["reply"] = "还需要最晚返回？"
        session.save()
        page = self.send_model(page, "在五一广场附近", [("update_plan", {
            "lodging_code": ORIGIN, "depart": "22:00"})])
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        frame = json.loads(self.last_transport.calls[0]["payload"]["messages"][0]["content"].split(
            "当前条件与可用资料\n", 1)[1])
        self.assertEqual(frame["pending_question"], {"slot": "lodging_code", "place_codes": []})

    def test_budget_correction_grouped_amount_and_hotel_scope(self):
        page = self.draft()
        for message, amount in (("预算不是50元，是80元", "80"), ("单人门票预算1,200元", "1200")):
            page = self.send_model(page, message, [("update_plan", {"budget_yuan": amount})])
            self.assertEqual(page.context["values"]["budget_yuan"], amount)
        page = self.send_model(page, "酒店预算400元", [("update_plan", {"uncertain_fields": ["budget_yuan"]})])
        self.assertEqual(page.context["values"]["budget_yuan"], "1200")
        self.assertIn("单人门票预算", page.context["chat_turns"][-1]["reply"])

    def test_explicit_clock_negative_mode_and_negative_saved_tool(self):
        page = self.send_model(self.draft(), "最晚08:00截止，不是单日游", [("update_plan", {
            "deadline": "08:00"})])
        self.assertEqual(page.context["values"]["deadline"], "08:00:00")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-30")
        before = self.client.session["itinerary_assistant_new"]["draft"]
        page = self.send_model(page, "不用按我的收藏来安排", [("use_saved_places", {"mode": "replace"})])
        after = self.client.session["itinerary_assistant_new"]["draft"]
        self.assertEqual(after["candidate_codes"], before["candidate_codes"])
        self.assertEqual(after["excluded_codes"], before["excluded_codes"])


class DeepSeekAssistantTests(V8ImportedCatalogMixin, TestCase):
    def test_t12_all_booking_phrasings_use_model_and_preserve_pending_budget(self):
        museum = "CS-REAL-04"
        for phrase in ("湖南省博物馆已预约", "湖南博物馆已预约", "全部都预约了"):
            with self.subTest(phrase=phrase):
                session = self.client.session
                session.pop("itinerary_assistant_new", None)
                session.save()
                page = self.send_model(self.client.get(reverse("planning:assistant")), "28号去博物馆", [
                    ("update_plan", {"trip_date": "2026-11-28", "origin_code": ORIGIN, "depart": "07:00",
                        "deadline": "22:00", 'add_candidates': [museum], "uncertain_fields": ["budget_yuan"]})])
                page = self.send_model(page, phrase, [("update_plan", {'confirm_reservations': [museum]})])
                self.assertEqual(len(self.last_transport.calls), 1)
                self.assertEqual(page.context["values"]["reservation_codes"], [museum])
                self.assertIn("单人门票预算", page.context["chat_turns"][-1]["reply"])
                draft = self.client.session["itinerary_assistant_new"]["draft"]
                self.assertEqual(draft["pending_question"]["slot"], "budget_yuan")
                self.assertFalse(page.context["can_generate"])

    def test_t12_http_mixed_intent_matrix(self):
        museum = "CS-REAL-04"
        request_sizes = []
        cases = (
            ("08:30出发，晚上8点前回来", {"depart": "08:30", "deadline": "20:00"}, {"depart": "08:30:00", "deadline": "20:00:00"}),
            ("预约了10:30的博物馆，早上8点出发", {"depart": "08:00", "confirm_reservations": [museum]}, {"depart": "08:00:00", "reservation_codes": [museum]}),
            ("早上7点出发，后天晚上10点前回来，湖南博物馆已预约", {"depart": "07:00", "deadline": "22:00", "return_date": "2026-11-30", "confirm_reservations": [museum]}, {"return_date": "2026-11-30"}),
            ("不去世界之窗，后天回来", {"exclude_places": ["CS-REAL-01"], "return_date": "2026-11-30"}, {"return_date": "2026-11-30"}),
            ("湖南博物馆已预约，其他选不用预约的景点", {"confirm_reservations": [museum], "reservation_preference": "not_required"}, {"reservation_codes": [museum], "candidate_codes": [museum]}),
            ("预算不超过 200", {"budget_yuan": "200"}, {"budget_yuan": "200"}),
            ("预算 200，一共去 3 个景点", {"budget_yuan": "200"}, {"budget_yuan": "200"}),
            ("不是 1000 是 1w", {"budget_yuan": "10000"}, {"budget_yuan": "10000"}),
            ("11月28日出发，不是27日", {"trip_date": "2026-11-28"}, {"trip_date": "2026-11-28"}),
            ("明天出发，后天回来", {"departure_date": "2026-11-27", "return_date": "2026-11-28"}, {"return_date": "2026-11-28"}),
            ("省博退票了", {"cancel_reservations": [museum]}, {"reservation_codes": []}),
            ("两个人出游，单人预算500", {"budget_yuan": "500"}, {"budget_yuan": "500"}),
            ("预算可能500，博物馆已预约", {"uncertain_fields": ["budget_yuan"], "confirm_reservations": [museum]}, {"budget_yuan": "100", "reservation_codes": [museum]}),
        )
        for message, proposal, expected in cases:
            with self.subTest(message=message):
                session = self.client.session
                session.pop("itinerary_assistant_new", None)
                session.save()
                page = self.send_model(self.client.get(reverse("planning:assistant")), "28号去博物馆", [
                    ("update_plan", {"trip_date": "2026-11-28", "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                        "budget_yuan": "100", 'add_candidates': [museum]})])
                page = self.send_model(page, message, [("update_plan", proposal)])
                self.assertEqual(len(self.last_transport.calls), 1)
                for field, value in expected.items():
                    actual = (page.context["multiday"] or {}) if field == "return_date" else page.context["values"]
                    self.assertEqual(actual.get(field), value)
                refreshed = self.client.get(reverse("planning:assistant"))
                self.assertEqual(refreshed.context["values"], page.context["values"])
                payload = self.last_transport.calls[0]["payload"]
                size = config().message_bytes(payload["messages"]) + len(json.dumps(payload["tools"], ensure_ascii=False).encode("utf-8"))
                request_sizes.append(size)
                self.assertLessEqual(size, 24000)
        print(f"T12 HTTP request bytes: min={min(request_sizes)}, max={max(request_sizes)}, limit=24000")

    def test_t12_http_short_answers_only_resolve_the_pending_slot(self):
        museum = "CS-REAL-04"
        for answer, slot, proposal, expected in (
            ("住五一广场", "lodging_code", {"lodging_code": ORIGIN, "budget_yuan": "900", 'add_candidates': []}, ORIGIN),
            ("1w", "budget_yuan", {"budget_yuan": "10000", 'add_candidates': []}, "10000"),
            ("免费", "budget_yuan", {"budget_yuan": "0", 'add_candidates': []}, "0"),
        ):
            with self.subTest(answer=answer):
                session = self.client.session
                session.pop("itinerary_assistant_new", None)
                session.save()
                page = self.send_model(self.client.get(reverse("planning:assistant")), "28号到29号去博物馆", [
                    ("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                        'add_candidates': [museum], "uncertain_fields": [slot]})])
                page = self.send_model(page, answer, [("update_plan", proposal)])
                self.assertEqual(len(self.last_transport.calls), 1)
                self.assertEqual(page.context["values"]["candidate_codes"], [museum])
                if slot == "lodging_code":
                    self.assertEqual(page.context["multiday"][slot], expected)
                    self.assertFalse(page.context["values"].get("budget_yuan"))
                else:
                    self.assertEqual(page.context["values"][slot], expected)
                page = self.send_model(page, "继续", [("chat", {"reply": "请继续补充条件。"})])
                frame = json.loads(self.last_transport.calls[0]["payload"]["messages"][0]["content"].split("当前条件与可用资料\n", 1)[1])
                self.assertEqual(frame["conditions"]["candidate_codes"], [museum])

    def test_t12_multiday_booking_and_other_venue_denial_preserve_dated_facts(self):
        museum, geology = "CS-REAL-04", "CS-REAL-22"
        page = self.send_model(self.client.get(reverse("planning:assistant")), "28号到29号去博物馆和地质馆", [
            ("update_plan", {"departure_date": "2026-11-28", "return_date": "2026-11-29",
                'add_candidates': [museum, geology], 'add_must_visit': [museum],
                'confirm_reservations': [f"2026-11-28 {geology}"]})])
        page = self.send_model(page, "湖南博物馆28号已预约，湖南省地质博物馆29号可能能约上，其他选不用预约的景点", [
            ("update_plan", {"confirm_reservations": [f"2026-11-28 {museum}"],
                "reservation_preference": "not_required"})])
        self.assertCountEqual(page.context["multiday"]["reservation_lines"], [f"2026-11-28 {museum}", f"2026-11-28 {geology}"])
        self.assertIn(museum, page.context["values"]["must_visit_codes"])

    def send_model(self, page, message, calls):
        import json
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [
            {"id": f"call_{index}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            }} for index, (name, arguments) in enumerate(calls)
        ]
        cfg = config()
        transport = MockTransport([MockResponse(body=body)])
        self.last_transport = transport
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            response = self.client.post(reverse("planning:assistant"), {
                "action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], "message": message,
            }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("error"), response.context.get("error"))
        return response

    def test_multiday_replay_asks_and_records_bookings_before_generating(self):
        url = reverse("planning:assistant")
        museum, geology = "CS-REAL-04", "CS-REAL-22"
        with patch("planning.assistant_tools.timezone.localdate", return_value=date(2026, 11, 27)):
            page = self.send_model(self.client.get(url), "周六想带孩子在长沙玩，帮我推荐景点。", [
                ("update_plan", {"trip_date": "2026-11-28", 'add_candidates': [geology, "CS-REAL-23"]}),
            ])
            # Restore the candidate list visible in the reproduction after the second turn.
            suggestion = {"tool": "update_plan", "arguments": {
                "return_date": "2026-11-29", "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                "budget_yuan": "4000", 'add_candidates': ["CS-REAL-10", museum, geology],
            }}
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value=suggestion)):
                page = self.client.post(url, {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
                    "message": "早上7点出发，后天晚上22点前回来，五一广场出发，预算4000"}, follow=True)
            self.assertContains(page, "还需要住宿附近的地点")
            page = self.send_model(page, "住宿也在五一广场附近", [
                ("update_plan", {"lodging_code": ORIGIN}),
            ])
            with self.subTest(turn="住宿补齐后仍应追问预约"):
                reply = page.context["chat_turns"][-1]["reply"]
                self.assertIn("湖南省博物馆、湖南省地质博物馆需预约，目前尚未确认", reply)
                self.assertIn("换成无需预约的景点", reply)
            page = self.send_model(page, "全部都预约了", [("update_plan", {'confirm_reservations': [museum, geology]})])
            with self.subTest(turn="记录预约陈述并追问日期"):
                self.assertContains(page, "湖南省博物馆、湖南省地质博物馆已预约，请补充各自的预约日期")
                self.assertContains(page, "已预约 · 日期待确认", count=2)
                self.assertFalse(page.context["can_generate"])
                self.assertFalse(page.context["multiday"].get("reservation_lines"))
                page = self.client.get(url)
                self.assertContains(page, "已预约 · 日期待确认", count=2)

            page = self.send_model(page, "湖南省博物馆是28号，湖南省地质博物馆是29号。", [
                ("update_plan", {'confirm_reservations': [f"2026-11-28 {museum}", f"2026-11-29 {geology}"]}),
            ])
            with self.subTest(turn="日期补齐后生成在正确日期保留景点"):
                self.assertIn("已确认预约", page.context["chat_turns"][-1]["reply"])
                self.assertContains(page, "已确认预约 · 2026-11-28")
                self.assertContains(page, "已确认预约 · 2026-11-29")
                result = self.client.post(url, {"action": "generate", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"]})
                self.assertEqual(result.status_code, 302)
                plan = MultiDayPlan.objects.get(owner=self.user)
                self.assertIn(museum, plan.days[0]["reservations"])
                self.assertIn(geology, plan.days[1]["reservations"])

    def test_relative_return_huidao_accepts_model_multiday_proposal(self):
        url = reverse("planning:assistant")
        with patch("planning.assistant_tools.timezone.localdate", return_value=date(2026, 11, 24)):
            page = self.send_model(self.client.get(url), "周六想带孩子在长沙玩，帮我推荐景点。", [
                ("update_plan", {"trip_date": "2026-11-28", 'add_candidates': ["CS-REAL-10", "CS-REAL-22", "CS-REAL-01", "CS-REAL-23"]}),
            ])
            page = self.send_model(page, "早上7点出发，后天晚上八点前回到，从五一广场出发，预算10000", [
                ("update_plan", {
                    "origin_code": ORIGIN, "depart": "07:00:00", "deadline": "20:00:00",
                    "budget_yuan": "10000", "recommendation_action": "recommend",
                    "return_date": "2026-11-30",
                }),
            ])
            self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-28")
            self.assertEqual(page.context["multiday"]["return_date"], "2026-11-30")
            self.assertContains(page, "还需要住宿附近的地点")

    def test_delete_add_and_piped_reservation_lines_with_times_all_persist(self):
        url = reverse("planning:assistant")
        museum, changsha_museum, window_world = "CS-REAL-04", "CS-REAL-21", "CS-REAL-01"
        with patch("planning.assistant_tools.timezone.localdate", return_value=date(2026, 11, 24)):
            page = self.send_model(self.client.get(url), "周六出发，后天八点前回到，从五一广场出发，住五一广场附近，预算10000，去烈士公园、动物园、靖港古镇、湖南省博物馆、长沙世界之窗，湖南省博物馆和长沙世界之窗必去。", [
                ("update_plan", {
                    "departure_date": "2026-11-28", "return_date": "2026-11-30",
                    "origin_code": ORIGIN, "lodging_code": ORIGIN,
                    "depart": "07:00", "deadline": "20:00", "budget_yuan": "10000",
                    'add_candidates': ["CS-REAL-32", "CS-REAL-10", "CS-REAL-08", museum, window_world],
                    'add_must_visit': [museum, window_world],
                }),
            ])
            self.assertEqual(page.context["values"]["deadline"], "20:00:00")

            page = self.send_model(page, "长沙世界之窗删掉，加上长沙博物馆", [
                ("update_plan", {
                    'add_candidates': [changsha_museum], 'remove_candidates': [window_world],
                }),
            ])
            self.assertNotIn(window_world, page.context["values"]["candidate_codes"])
            self.assertIn(changsha_museum, page.context["values"]["candidate_codes"])
            self.assertEqual(page.context["values"]["must_visit_codes"], [museum])

            page = self.send_model(page, "全部预约了", [
                ("update_plan", {'confirm_reservations': [museum, changsha_museum]})])
            self.assertContains(page, "已预约 · 日期待确认", count=2)

            page = self.send_model(page, "湖南博物馆是28号早上10点，长沙博物馆是29号下午五点", [
                ("update_plan", {
                    'confirm_reservations': [f"{museum}|2026-11-28", f"{changsha_museum}|2026-11-29"],
                }),
            ])
            self.assertContains(page, "已确认预约 · 2026-11-28")
            self.assertContains(page, "已确认预约 · 2026-11-29")
            self.assertTrue(page.context["can_generate"])

    def ready_draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "11月14日从五一广场出发，早上七点出发，晚上十点返回，预算10000，推荐烈士公园", [
                ("update_plan", {"trip_date": "2026-11-14", "origin_code": ORIGIN,
                               "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
                               'add_candidates': [ROUTE_TODAY[1]]}),
            ])

    def test_real_adapter_tolerates_metadata_and_short_lodging_answer(self):
        page = self.ready_draft()
        page = self.send_model(page, "22号晚上十点前回来，预算10000", [
            ("update_plan", {"return_date": "2026-11-22", "budget_yuan": "10000",
                "uncertain_fields": ["lodging_code", "new_annotation"]}),
        ])
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-14")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertContains(page, "还需要住宿附近的地点")
        page = self.send_model(page, "在五一广场附近", [
            ("update_plan", {"lodging_code": ORIGIN, "depart": "22:00"}),
        ])
        self.assertTrue(page.context["can_generate"])
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        self.assertEqual(page.context["values"]["depart"], "07:00:00")

    def test_real_adapter_location_edit_preserves_times(self):
        page = self.ready_draft()
        page = self.send_model(page, "22号回到", [("update_plan", {"return_date": "2026-11-22"})])
        page = self.send_model(page, "从五一广场出发，住在五一广场附近，先安排不用预约的景点", [
            ("update_plan", {"return_date": "2026-11-22", "lodging_code": ORIGIN,
                "depart": "22:00", "deadline": "22:00", "reservation_preference": "not_required"}),
        ])
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(page.context["values"]["deadline"], "22:00:00")
        self.assertEqual(page.context["values"]["reservation_preference"], "not_required")

    def test_real_adapter_queries_cannot_drop_deadline_change(self):
        page = self.ready_draft()
        page = self.send_model(page, "顺便查一下湖南省博物馆和长沙生态动物园的门票，另外把最晚返回改成21点", [
            ("update_plan", {"deadline": "21:00"}),
            ("find_places", {"query": "湖南省博物馆"}),
            ("find_places", {"query": "长沙生态动物园"}),
        ])
        self.assertEqual(page.context["values"]["deadline"], "21:00:00")
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(len(page.context["place_results"]), 2)
        self.assertContains(page, "最晚返回改为21:00")

    def test_uncertain_known_date_is_retained_but_blocks_until_clarified(self):
        page = self.ready_draft()
        page = self.send_model(page, "出游日期可能改到22号，也可能还是原来那天", [
            ("update_plan", {"trip_date": "2026-11-22", "uncertain_fields": ["trip_date", "unknown"]}),
        ])
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-14")
        self.assertFalse(page.context["can_generate"])
        blocked = self.client.post(reverse("planning:assistant"), {
            "action": "generate", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"],
        })
        self.assertEqual(blocked.status_code, 302)
        blocked = self.client.get(blocked.url)
        self.assertTrue(blocked.context["error"])
        self.assertFalse(Trip.objects.exists())
        page = self.send_model(blocked, "还是原来的11月14日出发", [
            ("update_plan", {"trip_date": "2026-11-14"}),
        ])
        self.assertTrue(page.context["can_generate"])

    def test_multiple_valid_tool_calls_are_preserved(self):
        import json
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [
            {"id": f"call_{index}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            }}
            for index, (name, arguments) in enumerate([
                ("update_plan", {"departure_date": "2026-11-12", "return_date": "2026-11-22",
                                             "lodging_code": ORIGIN, "reply": "住在五一广场附近"}),
                ("find_places", {"query": ROUTE_TODAY[0]}),
                ("find_places", {"query": ROUTE_TODAY[1]}),
            ])
        ]
        self.config = config()
        self.transport = MockTransport([MockResponse(body=body)])
        self.deepseek = DeepSeekClient(self.config, self.transport)
        result = self.invoke()
        self.assertEqual(result["tool"], "batch")
        self.assertEqual(len(result["arguments"]["calls"]), 3)
    def test_valid_catalog_origin_proposal_is_not_filtered_by_wording(self):
        context = {"conditions": {}, "origins": [
            {"code": ORIGIN, "name": "五一广场附近", "aliases": ["五一广场", "五一"]},
        ]}
        for text, expected in (("明天带我出去玩", ORIGIN), ("从五一那边走", ORIGIN)):
            with self.subTest(text=text):
                self.mock_client("update_plan", '{"origin_code":"CS-START-PRESET-01","trip_date":"2026-11-12"}')
                from .assistant_turn import normalize_decision
                result = normalize_decision(assistant_deepseek._call(self.deepseek, message=text, context=context),
                                            message=text, context=context)
                self.assertEqual(result["arguments"].get("origin_code"), expected)

    def test_planning_tool_accepts_optional_reply_without_dropping_conditions(self):
        self.mock_client("update_plan",
                         '{"departure_date":"2026-11-12","return_date":"2026-11-22",'
                         '"lodging_code":"CS-START-PRESET-01","reply":"住宿地已经记下。"}')
        with patch("planning.ai_services.build_client", return_value=self.deepseek):
            result = assistant_deepseek.interpret(
                message="11月12日出发22号回来，住宿地选五一广场附近",
                context={"today": "2026-11-07"}, user=self.user, trip_id=None,
                request_key="reply-with-dated-plan",
            )
        self.assertEqual(result["tool"], "update_plan")
        self.assertEqual(result["arguments"]["lodging_code"], ORIGIN)
        self.assertEqual(result["arguments"]["reply"], "住宿地已经记下。")

    def mock_client(self, name, arguments):
        body = chat_body(None, finish_reason="tool_calls")
        body["choices"][0]["message"]["tool_calls"] = [
            {"id": "call_example", "type": "function", "function": {"name": name, "arguments": arguments}},
        ]
        self.transport = MockTransport([MockResponse(body=body)])
        self.config = config()
        self.deepseek = DeepSeekClient(self.config, self.transport)

    def invoke(self, key="test-deepseek-assistant"):
        with patch("planning.ai_services.build_client", return_value=self.deepseek):
            return assistant_deepseek.interpret(
                message="周六带孩子去长沙", context={"today": "2026-11-07"},
                user=self.user, trip_id=None, request_key=key,
            )

    def test_live_provider_contract_from_page_and_budget_settlement(self):
        self.mock_client("update_plan", '{"trip_date":"2026-11-07"}')
        with (patch("planning.ai_services.build_client", return_value=self.deepseek),
              patch("planning.ai_services.load_config", return_value=self.config)):
            page = self.client.get(reverse("planning:assistant"))
            self.assertTrue(page.context["provider_available"])
            data = {"action": "message", "request_key": page.context["form_key"], "draft_version": page.context["draft_version"], "message": "今天带孩子玩"}
            response = self.client.post(reverse("planning:assistant"), data, follow=True)
            self.assertEqual(response.context["values"]["trip_date"], "2026-11-07")
            self.assertEqual(len(response.context["missing_keys"]), 5)
            self.assertEqual(self.client.post(reverse("planning:assistant"), data).status_code, 302)
        self.assertEqual(len(self.transport.calls), 1)
        request = self.transport.calls[0]["payload"]
        self.assertEqual(request["tool_choice"], "required")
        self.assertEqual(request["thinking"], {"type": "disabled"})
        self.assertNotIn("response_format", request)
        ledger = AiLedger.objects.get(stage="assistant-tools")
        self.assertEqual((ledger.status, ledger.settled_micros), ("settled", 300))
        self.assertEqual(AiBudget.current().reserved_micros, 0)
        self.assertFalse(Trip.objects.exists())

    def test_replay_does_not_recharge_and_invalid_tool_is_rejected(self):
        self.mock_client("open_publish_preview", '{"url":"https://example.test/"}')
        for _ in range(2):
            with self.assertRaises(InvalidInput):
                self.invoke()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(AiLedger.objects.filter(stage="assistant-tools").count(), 1)
        from .models import IdempotencyRecord
        saved = IdempotencyRecord.objects.get(scope="assistant-deepseek")
        self.assertEqual(saved.response_json["error"], "invalid_tool")
        self.assertIn("diagnostic", saved.response_json)

    def test_provider_chat_reply_can_include_partial_conditions(self):
        self.mock_client("update_plan", '{"reply":"当然可以，我们可以慢慢安排。","trip_date":"2026-11-12"}')
        self.assertEqual(self.invoke(), {
            "tool": "update_plan", "arguments": {"reply": "当然可以，我们可以慢慢安排。",
                                         "trip_date": "2026-11-12"},
        })

    def test_insufficient_budget_blocks_outbound_request(self):
        self.mock_client("update_plan", "{}")
        AiBudget.objects.filter(pk=AiBudget.current().pk).update(budget_micros=1)
        for _ in range(2):
            with self.assertRaises(BudgetExhausted):
                self.invoke()
        self.assertFalse(self.transport.calls)
        self.assertFalse(AiLedger.objects.filter(stage="assistant-tools").exists())
