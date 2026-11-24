from datetime import date
from pathlib import Path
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
from .test_realdata_business_v8 import ORIGIN, ROUTE_TODAY, TEST_PASSWORD, V8ImportedCatalogMixin


class AssistantTests(V8ImportedCatalogMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planning:assistant")

    def post(self, page, action, **values):
        return self.client.post(page.request["PATH_INFO"], {
            "action": action, "request_key": page.context["request_keys"][action], "draft_version": page.context["draft_version"], **values,
        })

    def form(self, **changes):
        return {
            "condition_form": "1", "trip_date": "2026-10-31", "origin_code": ORIGIN,
            "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
            "candidate_codes": ROUTE_TODAY, "must_visit_codes": [ROUTE_TODAY[0]],
            "reservation_date": "2026-10-31", "reservation_codes": [ROUTE_TODAY[0]],
            **changes,
        }

    def provider(self, tool, arguments):
        return self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": tool, "arguments": arguments,
        }))

    def create_and_adopt(self):
        page = self.client.get(self.url + "?local=1")
        result = self.post(page, "generate", **self.form())
        self.assertEqual(result.status_code, 302, getattr(result, "context", None))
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

    def test_partial_conditions_then_confirmation_runs_ga_with_seed(self):
        page = self.client.get(self.url)
        self.assertContains(self.client.get(reverse("home")), self.url)
        with self.provider("plan_trip", {"trip_date": "2026-10-31"}):
            page = self.post(page, "message", message="周六出游")
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        self.assertEqual(page.context["missing_keys"],
                         ["origin_code", "depart", "deadline", "budget_yuan", "candidate_codes"])
        page = self.client.get(self.url)
        self.assertNotContains(page, 'id="assistant-conditions"')
        self.assertContains(page, "还需要出发地点、出发时间、最晚返回、单人门票预算、想去的景点")
        self.assertContains(page, "周六出游")
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        with self.provider("plan_trip", {
            "budget_yuan": "100", "candidate_codes": list(ROUTE_TODAY), "seed_order": list(ROUTE_TODAY),
        }):
            page = self.post(page, "message", message="预算100元，去这两个景点",
                             condition_form="1", trip_date="2026-10-31", depart="09:00")
        self.assertEqual(page.context["values"]["depart"], "09:00:00")
        self.assertEqual(page.context["missing_keys"], ["origin_code", "deadline"])
        missing = self.post(page, "generate", **self.form(deadline=""))
        self.assertContains(missing, "请补齐标出的行程条件")
        self.assertFalse(Trip.objects.exists())
        self.assertFalse(SearchRun.objects.exists())
        result = self.post(missing, "generate", **self.form())
        self.assertEqual(result.status_code, 302)
        run = SearchRun.objects.get()
        self.assertEqual(run.input_snapshot["seed_routes"], [list(ROUTE_TODAY)])
        self.assertEqual(run.input_snapshot["seed_sources"], ["assistant"])
        self.assertContains(self.client.get(result.url), "使用这条路线")
        repeated = self.post(missing, "generate", **self.form())
        self.assertEqual(repeated.url, result.url)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(SearchRun.objects.count(), 1)

    def test_unmatched_departure_offers_a_supported_origin(self):
        page = self.client.get(self.url)
        with self.provider("plan_trip", {"uncertain_fields": ["origin_code"]}):
            page = self.post(page, "message", message="出发地点长沙动物园")
        self.assertIn("origin_code", page.context["missing_keys"])
        self.assertContains(page, "请回复「从五一广场附近出发」以确认起点。")
        with self.provider("plan_trip", {"origin_code": ORIGIN}):
            page = self.post(page, "message", message="从五一广场附近出发")
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        self.assertNotIn("origin_code", page.context["missing_keys"])

    def test_conflicting_day_explains_previous_date_and_preserves_other_fields(self):
        page = self.client.get(self.url)
        with self.provider("plan_trip", {"trip_date": "2026-11-14"}):
            page = self.post(page, "message", message="周六想带孩子在长沙玩")
        with self.provider("plan_trip", {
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

        provider = Mock(return_value={"tool": "plan_trip", "arguments": {"trip_date": "2026-11-22"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "message", message="改成11月22日当天")
        self.assertEqual(provider.call_args.kwargs["context"]["date_before_clarification"], "2026-11-14")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-22")
        self.assertEqual(page.context["values"]["deadline"], "19:00:00")

    def test_same_conversation_generates_a_multiday_route_after_lodging_is_supplied(self):
        page = self.client.get(self.url)
        self.assertNotContains(page, reverse("planning:multiday_create"))
        with self.provider("plan_trip", {
            "trip_date": "2026-11-14", "recommended_codes": [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="周六带孩子去烈士公园")
        with self.provider("explain_multiday_request", {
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

        provider = Mock(return_value={"tool": "plan_trip", "arguments": {"trip_date": "2026-11-14"}})
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(refused, "message", message="那只规划11月14日当天")
        self.assertEqual(provider.call_args.kwargs["context"]["multiday"]["return_date"], "2026-11-22")
        self.assertTrue(page.context["can_generate"])

        with self.provider("explain_multiday_request", {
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
        with self.provider("plan_trip", {
            "trip_date": "2026-11-14", "recommended_codes": [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="周六想带孩子在长沙玩，帮我推荐景点")
        with self.provider("explain_multiday_request", {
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
            return {"tool": "explain_multiday_request", "arguments": {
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
        with self.provider("plan_trip", {"trip_date": "2026-11-14", "budget_yuan": "200"}):
            page = self.post(page, "message", message="周六玩，门票两百以内")
        values = dict(page.context["values"])
        with self.provider("chat", {"reply": "可以慢慢安排。你更喜欢逛展，还是到户外走走？"}):
            page = self.post(page, "message", message="我还没想好怎么玩")
        self.assertContains(page, "你更喜欢逛展，还是到户外走走？")
        self.assertEqual(page.context["values"], values)
        self.assertFalse(Trip.objects.exists())

    def test_no_reservation_preference_replaces_old_suggestions(self):
        page = self.client.get(self.url)
        with self.provider("plan_trip", {"trip_date": "2026-11-12", "recommended_codes": list(ROUTE_TODAY)}):
            page = self.post(page, "message", message="你推荐这些景点")
        with self.provider("plan_trip", {"reservation_preference": "not_required"}):
            page = self.post(page, "message", message="只安排不用预约的景点，其他不变")
        self.assertEqual(page.context["values"]["recommended_codes"], [ROUTE_TODAY[1]])
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-12")
        self.assertContains(page, "免预约")
        self.assertFalse(any(row["reservation"] == "required" for row in page.context["plan_card"]["places"]))

    def test_no_reservation_recommendations_can_be_selected_by_backend(self):
        page = self.client.get(self.url)
        with self.provider("explain_multiday_request", {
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
        with self.provider("explain_multiday_request", {
            "departure_date": "2026-11-12", "return_date": "2026-11-22",
            "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
            "recommended_codes": [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="12号到22号去玩")
        with self.provider("batch", {"calls": [
            {"tool": "explain_multiday_request", "arguments": {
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
        with self.provider("chat", {
            "trip_date": "2026-11-12", "recommended_codes": [ROUTE_TODAY[1]],
            "reply": "明天可以去公园走走。你准备几点出发？",
        }):
            page = self.post(page, "message", message="明天我要出去玩，帮我安排景点")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-12")
        with self.provider("explain_multiday_request", {
            "departure_date": "2026-11-22", "return_date": "2026-11-22",
            "uncertain_fields": ["trip_date"], "origin_code": ORIGIN,
            "budget_yuan": "10000", "depart": "07:00", "deadline": "22:00",
        }):
            page = self.post(page, "message", message="你来推荐景点，预算10000，早上七点出发，22号晚上十点前回来")
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-12")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertEqual(page.context["values"]["budget_yuan"], "10000")
        self.assertContains(page, "还需要住宿附近的地点")
        with self.provider("chat", {"lodging_code": ORIGIN, "reply": "好的，住在五一广场附近。"}):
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
        with self.provider("explain_multiday_request", {
            "departure_date": "2026-11-22", "return_date": "2026-11-22",
            "uncertain_fields": ["trip_date"], "origin_code": ORIGIN,
            "budget_yuan": "10000", "depart": "07:00", "deadline": "22:00",
            "recommended_codes": [ROUTE_TODAY[1]],
        }):
            page = self.post(page, "message", message="你推荐，预算10000，7点走，22号晚上10点回")
        self.assertEqual(page.context["values"]["budget_yuan"], "10000")
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertEqual(page.context["multiday"]["departure_date"], "")
        self.assertFalse(page.context["can_generate"])
        self.assertIn("出发日期", page.context["chat_turns"][-1]["reply"])
        self.assertNotContains(page, "请核对出发日期和返程日期。")

    def test_manual_dates_stay_on_the_assistant_page_until_lodging_is_selected(self):
        page = self.client.get(self.url + "?local=1")
        result = self.post(page, "generate", **self.form(
            trip_date="2026-11-14", return_date="2026-11-16", reservation_codes=[], must_visit_codes=[],
            candidate_codes=[ROUTE_TODAY[1]],
        ))
        self.assertNotContains(result, 'name="lodging"')
        self.assertNotContains(result, '手动填写条件')
        self.assertTrue(result.context["manual_open"])
        self.assertFalse(MultiDayPlan.objects.exists())
        data = result.context["multiday_form"].initial
        data["lodging"] = Place.objects.get(code="CS-REAL-01").pk
        data.pop("request_key")
        preview = self.post(result, "generate", multiday_form="1", **data)
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertRedirects(preview, reverse("planning:multiday_detail", args=[plan.pk]))
        self.assertEqual(len(plan.days), 3)

    def test_explicit_single_day_mode_clears_old_range_and_dated_bookings(self):
        page = self.client.get(self.url)
        with self.provider("explain_multiday_request", {
            "departure_date": "2026-11-12", "return_date": "2026-11-22", "origin_code": ORIGIN,
            "lodging_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
            "recommended_codes": list(ROUTE_TODAY), "reservation_lines": [f"2026-11-13 {ROUTE_TODAY[0]}"],
        }):
            page = self.post(page, "message", message="12号出发22号回来，住五一广场附近")
        with self.provider("explain_multiday_request", {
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
        with self.provider("revise_trip", {"budget_yuan": "0", "trip_date": "2026-11-07"}):
            page = self.post(page, "message", message="改到下周六，门票预算0元",
                             **self.form())
        self.assertEqual(page.context["values"]["reservation_codes"], [])
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        preview = self.post(page, "generate", **self.form(
            trip_date="2026-11-07", budget_yuan="0", reservation_date="2026-11-07",
        ))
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
            page = self.post(page, "message", message="分享这条路线", **self.form())
        self.assertContains(page, "打开发布预览")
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

    @override_settings(ITINERARY_ASSISTANT_PROVIDER=None)
    def test_unavailable_provider_preserves_legacy_submission_without_manual_panel(self):
        page = self.client.get(self.url)
        page = self.post(page, "message", message="我想周六去长沙")
        self.assertContains(page, "助手暂不可用")
        self.assertNotContains(page, "使用本地算法生成路线")
        self.assertNotContains(page, "手动填写条件")
        self.assertFalse(Trip.objects.exists())
        page = self.post(page, "message", message="试试别的", **self.form())
        self.assertEqual(page.context["values"]["origin_code"], ORIGIN)
        self.assertFalse(Trip.objects.exists())
        self.assertEqual(self.post(page, "generate", **self.form()).status_code, 302)

    def test_manual_panel_is_absent_even_through_legacy_local_entry(self):
        with self.provider("plan_trip", {}):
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
        provider = Mock(return_value={"tool": "plan_trip", "arguments": {"trip_date": "2026-11-14"}})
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
        with self.provider("plan_trip", {
            "trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00",
            "budget_yuan": "100", "candidate_codes": list(ROUTE_TODAY), "must_visit_codes": [required_code],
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
        with self.provider("plan_trip", {"reservation_codes": [required_code]}):
            page = self.post(page, "message", message="我已经预约好了湖南美术馆")
        self.assertContains(page, "已确认预约")
        self.assertContains(page, optional.name + "的预约要求待核实")
        self.assertNotContains(page, "去官网预约")
        self.assertContains(page, "也可以先用其他景点生成路线")
        self.assertTrue(page.context["can_generate"])

    def test_all_booked_confirms_only_known_required_places_in_the_current_draft(self):
        required, no_reservation = ROUTE_TODAY
        page = self.client.get(self.url)
        with self.provider("plan_trip", {
            "trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00",
            "budget_yuan": "100", "recommended_codes": list(ROUTE_TODAY),
        }):
            page = self.post(page, "message", message="帮我安排这两处景点")
        with self.provider("plan_trip", {"uncertain_fields": ["reservation_codes"], "reservation_codes": [required]}):
            page = self.post(page, "message", message="我可能预约过")
        self.assertNotContains(page, "请重新确认待补条件")
        self.assertFalse(page.context["values"].get("reservation_codes"))

        provider = Mock(side_effect=AssertionError("explicit confirmation should not call the model"))
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
            page = self.post(page, "message", message="都预约了。")
        provider.assert_not_called()
        self.assertEqual(page.context["values"]["reservation_codes"], [required])
        self.assertEqual(page.context["values"]["trip_date"], "2026-10-31")
        self.assertContains(page, "已确认预约")
        self.assertContains(page, "无需预约")
        self.assertTrue(page.context["can_generate"])
        self.assertFalse(Trip.objects.exists())

        Place.objects.get(code=no_reservation).versions.update(requires_reservation_status="unknown")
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
                with self.provider("plan_trip", {
                    "trip_date": "2026-11-28", "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                    "budget_yuan": "4000", "recommended_codes": [*required, "CS-REAL-10"],
                }):
                    page = self.post(self.client.get(self.url), "message", message="推荐周六的景点")
                self.assertContains(page, "湖南省博物馆、湖南省地质博物馆需预约，目前尚未确认")
                with self.provider("plan_trip", {} if expected else {"reservation_codes": required}):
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
    def test_multiday_booking_confirmation_on_desktop_and_mobile(self):
        museum, geology = "CS-REAL-04", "CS-REAL-22"
        script = Path(__file__).with_name("assistant_browser.cjs")
        for width in (1440, 390):
            with self.subTest(width=width):
                provider = Mock(side_effect=[
                    {"tool": "plan_trip", "arguments": {"trip_date": "2026-11-28", "recommended_codes": [geology]}},
                    {"tool": "explain_multiday_request", "arguments": {"return_date": "2026-11-29", "origin_code": ORIGIN,
                        "depart": "07:00", "deadline": "22:00", "budget_yuan": "4000",
                        "recommended_codes": ["CS-REAL-10", museum, geology]}},
                    {"tool": "explain_multiday_request", "arguments": {"lodging_code": ORIGIN}},
                    {"tool": "explain_multiday_request", "arguments": {"reservation_lines": [
                        f"2026-11-28 {museum}", f"2026-11-29 {geology}",
                    ]}},
                    {"tool": "explain_multiday_request", "arguments": {"reservation_lines": [f"{museum}|2026-11-28 10:00"]}},
                    {"tool": "explain_multiday_request", "arguments": {"return_date": "2026-12-12"}},
                ])
                with self.settings(ITINERARY_ASSISTANT_PROVIDER=provider):
                    run = subprocess.run(
                        ["node", str(script), self.live_server_url, self.user.username, TEST_PASSWORD, str(width)],
                        capture_output=True, text=True, encoding="utf-8", timeout=75,
                    )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                plan = MultiDayPlan.objects.filter(owner=self.user).latest("pk")
                self.assertIn(museum, plan.days[0]["reservations"])
                self.assertIn(geology, plan.days[1]["reservations"])

    def test_mobile_assistant_from_home_to_adoption(self):
        provider = Mock(side_effect=[
            {"tool": "plan_trip", "arguments": {"trip_date": "2026-10-31"}},
            {"tool": "plan_trip", "arguments": {
                "origin_code": ORIGIN, "depart": "09:00", "deadline": "18:00", "budget_yuan": "100",
                "recommended_codes": list(ROUTE_TODAY), "seed_order": list(ROUTE_TODAY),
            }},
            {"tool": "plan_trip", "arguments": {"reservation_codes": [ROUTE_TODAY[0]]}},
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


class DeepSeekAssistantTests(V8ImportedCatalogMixin, TestCase):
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
        with (patch("planning.ai_services.build_client", return_value=DeepSeekClient(cfg, transport)),
              patch("planning.ai_services.load_config", return_value=cfg)):
            response = self.client.post(reverse("planning:assistant"), {
                "action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"], "message": message,
            })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("error"), response.context.get("error"))
        return response

    def test_mixed_date_query_and_budget_edit_preserve_single_day_booking(self):
        museum = "CS-REAL-04"
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "11月28日从五一广场出发，早上7点出发，20:00返回，预算200，想去湖南省博物馆", [
                ("plan_trip", {"trip_date": "2026-11-28", "origin_code": ORIGIN,
                               "depart": "07:00", "deadline": "20:00", "budget_yuan": "200",
                               "candidate_codes": [museum]}),
            ])
        page = self.send_model(page, "湖南省博物馆已经预约了", [])
        page = self.send_model(page, "查湖南省博物馆29号开不开，预算改成300", [
            ("find_places", {"query": museum, "trip_date": "2026-11-29"}),
            ("plan_trip", {"trip_date": "2026-11-29", "reservation_codes": [], "budget_yuan": 300}),
        ])
        self.assertEqual(page.context["place_results"][0]["day"].isoformat(), "2026-11-29")
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-28")
        self.assertEqual(page.context["values"]["reservation_codes"], [museum])
        self.assertEqual(page.context["values"]["budget_yuan"], "300")
        before = page.context["values"]
        page = self.send_model(page, "为什么这样安排？", [
            ("plan_trip", {"trip_date": "2026-11-30", "reservation_codes": [], "budget_yuan": 1}),
        ])
        self.assertEqual(page.context["values"], before)

    def test_multiday_booking_questions_do_not_confirm_and_location_short_answer_resolves(self):
        museum = "CS-REAL-04"
        page = self.send_model(self.client.get(reverse("planning:assistant")),
            "11月28日到30日自驾，从五一广场出发，早上7点出发，22:00返回，预算200，湖南省博物馆必去", [
                ("explain_multiday_request", {"departure_date": "2026-11-28", "return_date": "2026-11-30",
                    "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00", "budget_yuan": "200",
                    "candidate_codes": [museum], "must_visit_codes": [museum]}),
            ])
        page = self.send_model(page, "住在目录外酒店", [("explain_multiday_request", {"lodging_code": ORIGIN})])
        self.assertContains(page, "不在当前可规划的住宿地点资料范围内")
        self.assertFalse(page.context["can_generate"])
        page = self.send_model(page, "五一", [("chat", {"reply": "收到。"})])
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        page = self.send_model(page, "湖南省博物馆已经预约了", [])
        for message, day in (("湖南省博物馆28号还能约吗？", "28"), ("湖南省博物馆29号还没预约", "29")):
            page = self.send_model(page, message, [
                ("explain_multiday_request", {"reservation_lines": [f"2026-11-{day} {museum}"]}),
            ])
            self.assertEqual(page.context["multiday"]["reservation_lines"], [])
        page = self.send_model(page, "每天早上8点出发，晚上9点回住宿", [
            ("explain_multiday_request", {"depart": "08:00", "deadline": "21:00"}),
        ])
        self.assertEqual(page.context["multiday"]["daily_depart"], "08:00:00")
        self.assertEqual(page.context["multiday"]["daily_deadline"], "21:00:00")
        self.assertEqual(page.context["values"]["deadline"], "22:00:00")

    def test_multiday_replay_asks_and_records_bookings_before_generating(self):
        url = reverse("planning:assistant")
        museum, geology = "CS-REAL-04", "CS-REAL-22"
        with patch("planning.assistant_tools.timezone.localdate", return_value=date(2026, 11, 27)):
            page = self.send_model(self.client.get(url), "周六想带孩子在长沙玩，帮我推荐景点。", [
                ("plan_trip", {"trip_date": "2026-11-28", "recommended_codes": [geology, "CS-REAL-23"]}),
            ])
            # Restore the candidate list visible in the reproduction after the second turn.
            suggestion = {"tool": "explain_multiday_request", "arguments": {
                "return_date": "2026-11-29", "origin_code": ORIGIN, "depart": "07:00", "deadline": "22:00",
                "budget_yuan": "4000", "recommended_codes": ["CS-REAL-10", museum, geology],
            }}
            with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value=suggestion)):
                page = self.client.post(url, {"action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"],
                    "message": "早上7点出发，后天晚上22点前回来，五一广场出发，预算4000"})
            self.assertContains(page, "还需要住宿附近的地点")
            page = self.send_model(page, "住宿也在五一广场附近", [
                ("explain_multiday_request", {"lodging_code": ORIGIN}),
            ])
            with self.subTest(turn="住宿补齐后仍应追问预约"):
                reply = page.context["chat_turns"][-1]["reply"]
                self.assertIn("湖南省博物馆、湖南省地质博物馆需预约，目前尚未确认", reply)
                self.assertIn("换成无需预约的景点", reply)
            page = self.send_model(page, "全部都预约了", [("explain_multiday_request", {})])
            with self.subTest(turn="记录预约陈述并追问日期"):
                self.assertContains(page, "湖南省博物馆、湖南省地质博物馆已预约，请补充各自的预约日期")
                self.assertContains(page, "已预约 · 日期待确认", count=2)
                self.assertFalse(page.context["can_generate"])
                self.assertFalse(page.context["multiday"].get("reservation_lines"))
                page = self.client.get(url)
                self.assertContains(page, "已预约 · 日期待确认", count=2)

            page = self.send_model(page, "湖南省博物馆是28号，湖南省地质博物馆是29号。", [
                ("explain_multiday_request", {}),
            ])
            with self.subTest(turn="日期补齐后生成在正确日期保留景点"):
                self.assertIn("已确认预约", page.context["chat_turns"][-1]["reply"])
                self.assertContains(page, "已确认预约 · 2026-11-28")
                self.assertContains(page, "已确认预约 · 2026-11-29")
                result = self.client.post(url, {"action": "generate", "request_key": page.context["request_keys"]["generate"], "draft_version": page.context["draft_version"]})
                self.assertEqual(result.status_code, 302)
                plan = MultiDayPlan.objects.get(owner=self.user)
                self.assertIn(museum, plan.days[0]["reservations"])
                self.assertIn(geology, plan.days[1]["reservations"])

    def test_relative_return_huidao_recovers_multiday_when_model_stays_single_day(self):
        url = reverse("planning:assistant")
        with patch("planning.assistant_tools.timezone.localdate", return_value=date(2026, 11, 24)):
            page = self.send_model(self.client.get(url), "周六想带孩子在长沙玩，帮我推荐景点。", [
                ("plan_trip", {"trip_date": "2026-11-28", "recommended_codes": ["CS-REAL-10", "CS-REAL-22", "CS-REAL-01", "CS-REAL-23"]}),
            ])
            page = self.send_model(page, "早上7点出发，后天晚上八点前回到，从五一广场出发，预算10000", [
                ("plan_trip", {
                    "origin_code": ORIGIN, "depart": "07:00:00", "deadline": "20:00:00",
                    "budget_yuan": "10000", "recommendation_action": "recommend",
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
                ("explain_multiday_request", {
                    "departure_date": "2026-11-28", "return_date": "2026-11-30",
                    "origin_code": ORIGIN, "lodging_code": ORIGIN,
                    "depart": "07:00", "deadline": "08:00", "budget_yuan": "10000",
                    "candidate_codes": ["CS-REAL-32", "CS-REAL-10", "CS-REAL-08", museum, window_world],
                    "must_visit_codes": [museum, window_world],
                }),
            ])
            self.assertEqual(page.context["values"]["deadline"], "20:00:00")

            page = self.send_model(page, "长沙世界之窗删掉，加上长沙博物馆", [
                ("explain_multiday_request", {
                    "candidate_codes": ["CS-REAL-32", "CS-REAL-10", "CS-REAL-08", museum, changsha_museum],
                    "must_visit_codes": [museum],
                }),
            ])
            self.assertNotIn(window_world, page.context["values"]["candidate_codes"])
            self.assertIn(changsha_museum, page.context["values"]["candidate_codes"])
            self.assertEqual(page.context["values"]["must_visit_codes"], [museum])

            page = self.send_model(page, "全部预约了", [("explain_multiday_request", {})])
            self.assertContains(page, "已预约 · 日期待确认", count=2)

            page = self.send_model(page, "湖南博物馆是28号早上10点，长沙博物馆是29号下午五点", [
                ("explain_multiday_request", {
                    "reservation_lines": [f"{museum}|2026-11-28", f"{changsha_museum}|2026-11-29"],
                }),
            ])
            self.assertContains(page, "已确认预约 · 2026-11-28")
            self.assertContains(page, "已确认预约 · 2026-11-29")
            self.assertTrue(page.context["can_generate"])

    def ready_draft(self):
        return self.send_model(self.client.get(reverse("planning:assistant")),
            "11月14日从五一广场出发，早上七点出发，晚上十点返回，预算10000，推荐烈士公园", [
                ("plan_trip", {"trip_date": "2026-11-14", "origin_code": ORIGIN,
                               "depart": "07:00", "deadline": "22:00", "budget_yuan": "10000",
                               "recommended_codes": [ROUTE_TODAY[1]]}),
            ])

    def test_real_adapter_tolerates_metadata_and_short_lodging_answer(self):
        page = self.ready_draft()
        page = self.send_model(page, "22号晚上十点前回来，预算10000", [
            ("explain_multiday_request", {"return_date": "2026-11-22", "budget_yuan": "10000",
                "uncertain_fields": ["return_date", "departure_date", "trip_mode", "lodging_code", "new_annotation"]}),
        ])
        self.assertEqual(page.context["multiday"]["departure_date"], "2026-11-14")
        self.assertEqual(page.context["multiday"]["return_date"], "2026-11-22")
        self.assertContains(page, "还需要住宿附近的地点")
        page = self.send_model(page, "在五一广场附近", [
            ("explain_multiday_request", {"lodging_code": ORIGIN, "depart": "22:00"}),
        ])
        self.assertTrue(page.context["can_generate"])
        self.assertEqual(page.context["multiday"]["lodging_code"], ORIGIN)
        self.assertEqual(page.context["values"]["depart"], "07:00:00")

    def test_real_adapter_location_edit_preserves_times(self):
        page = self.ready_draft()
        page = self.send_model(page, "从五一广场出发，住在五一广场附近，先安排不用预约的景点", [
            ("explain_multiday_request", {"return_date": "2026-11-22", "lodging_code": ORIGIN,
                "depart": "22:00", "deadline": "22:00", "reservation_preference": "not_required"}),
        ])
        self.assertEqual(page.context["values"]["depart"], "07:00:00")
        self.assertEqual(page.context["values"]["deadline"], "22:00:00")
        self.assertEqual(page.context["values"]["reservation_preference"], "not_required")

    def test_real_adapter_queries_cannot_drop_deadline_change(self):
        page = self.ready_draft()
        page = self.send_model(page, "顺便查一下湖南省博物馆和长沙生态动物园的门票，另外把最晚返回改成21点", [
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
            ("plan_trip", {"trip_date": "2026-11-22", "uncertain_fields": ["trip_date", "unknown"]}),
        ])
        self.assertEqual(page.context["values"]["trip_date"], "2026-11-14")
        self.assertFalse(page.context["can_generate"])
        blocked = self.client.post(reverse("planning:assistant"), {
            "action": "generate", "request_key": page.context["request_keys"]["generate"], "draft_version": page.context["draft_version"],
        })
        self.assertFalse(Trip.objects.exists())
        page = self.send_model(blocked, "还是原来的11月14日出发", [
            ("plan_trip", {"trip_date": "2026-11-14"}),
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
                ("explain_multiday_request", {"departure_date": "2026-11-12", "return_date": "2026-11-22",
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
    def test_origin_requires_a_location_from_user_messages(self):
        context = {"conditions": {}, "origins": [
            {"code": ORIGIN, "name": "五一广场附近", "aliases": ["五一广场", "五一"]},
        ]}
        for text, expected in (("明天带我出去玩", None), ("从五一那边走", ORIGIN)):
            with self.subTest(text=text):
                self.mock_client("plan_trip", '{"origin_code":"CS-START-PRESET-01","trip_date":"2026-11-12"}')
                result = assistant_deepseek._call(self.deepseek, message=text, context=context)
                self.assertEqual(result["arguments"].get("origin_code"), expected)

    def test_planning_tool_accepts_optional_reply_without_dropping_conditions(self):
        self.mock_client("explain_multiday_request",
                         '{"departure_date":"2026-11-12","return_date":"2026-11-22",'
                         '"lodging_code":"CS-START-PRESET-01","reply":"住宿地已经记下。"}')
        with patch("planning.ai_services.build_client", return_value=self.deepseek):
            result = assistant_deepseek.interpret(
                message="11月12日出发22号回来，住宿地选五一广场附近",
                context={"today": "2026-11-07"}, user=self.user, trip_id=None,
                request_key="reply-with-dated-plan",
            )
        self.assertEqual(result["tool"], "explain_multiday_request")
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
        self.mock_client("plan_trip", '{"trip_date":"2026-11-07"}')
        with (patch("planning.ai_services.build_client", return_value=self.deepseek),
              patch("planning.ai_services.load_config", return_value=self.config)):
            page = self.client.get(reverse("planning:assistant"))
            self.assertTrue(page.context["provider_available"])
            data = {"action": "message", "request_key": page.context["request_keys"]["message"], "draft_version": page.context["draft_version"], "message": "今天带孩子玩"}
            response = self.client.post(reverse("planning:assistant"), data)
            self.assertEqual(response.context["values"]["trip_date"], "2026-11-07")
            self.assertEqual(len(response.context["missing_keys"]), 5)
            self.assertEqual(self.client.post(reverse("planning:assistant"), data).status_code, 200)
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
        self.mock_client("chat", '{"reply":"当然可以，我们可以慢慢安排。","trip_date":"2026-11-12"}')
        self.assertEqual(self.invoke(), {
            "tool": "plan_trip", "arguments": {"reply": "当然可以，我们可以慢慢安排。",
                                              "trip_date": "2026-11-12", "uncertain_fields": []},
        })

    def test_insufficient_budget_blocks_outbound_request(self):
        self.mock_client("plan_trip", "{}")
        AiBudget.objects.filter(pk=AiBudget.current().pk).update(budget_micros=1)
        for _ in range(2):
            with self.assertRaises(BudgetExhausted):
                self.invoke()
        self.assertFalse(self.transport.calls)
        self.assertFalse(AiLedger.objects.filter(stage="assistant-tools").exists())
