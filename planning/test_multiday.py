from django.test import TestCase
from django.urls import reverse

from catalog.models import Place
from .models import MultiDayPlan, Trip
from .test_realdata_business import ORIGIN, ROUTE_TODAY, V8ImportedCatalogMixin


class MultiDayPlanningTests(V8ImportedCatalogMixin, TestCase):
    def test_detail_uses_friendly_origin_and_lodging_without_changing_saved_names(self):
        origin = Place.objects.get(code=ORIGIN)
        original_name = origin.name
        day = {"date": "2026-11-28", "origin_code": ORIGIN, "destination_code": ORIGIN,
               "origin_name": original_name, "destination_name": original_name, "order": [],
               "depart_sod": 32400, "result": {"finish_sod": 64800, "segments": [],
                   "cumulative_ticket_cents": 0, "total_drive_seconds": 0}}
        plan = MultiDayPlan.objects.create(owner=self.user, name="名称展示", start_date="2026-11-28",
            end_date="2026-11-29", origin=origin, lodging=origin, budget_cents=10000,
            conditions={}, days=[day], catalog_revision=1)
        response = self.client.get(reverse("planning:multiday_detail", args=[plan.pk]))
        self.assertContains(response, "五一广场附近", count=4)
        self.assertNotContains(response, original_name)
        origin.refresh_from_db()
        plan.refresh_from_db()
        self.assertEqual(origin.name, original_name)
        self.assertEqual(plan.days, [day])

    def test_t19_form_clears_assistant_draft_only_after_success(self):
        from unittest.mock import patch
        from .errors import InvalidInput

        origin = Place.objects.get(code=ORIGIN)
        park = Place.objects.get(code="CS-REAL-32")
        old = {"values": {"budget_yuan": "55"}, "chat_turns": [{"user": "旧草稿", "reply": "已记录"}]}
        session = self.client.session
        session["itinerary_assistant_new"] = old
        session.save()
        data = {"name": "新跨日计划", "start_date": "2026-11-28", "end_date": "2026-11-29",
            "origin": origin.pk, "lodging": origin.pk, "budget": "100", "candidates": [park.pk],
            "depart": "08:00", "deadline": "20:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "request_key": "b849bc41-e2d2-423b-b624-ac8116da3e34"}
        url = reverse("planning:multiday_create")
        self.assertEqual(self.client.post(url, {**data, "budget": "invalid"}).status_code, 200)
        self.assertEqual(self.client.session["itinerary_assistant_new"], old)
        with patch("planning.multiday_views.generate_from_form", side_effect=InvalidInput("测试生成失败")):
            self.assertContains(self.client.post(url, data), "测试生成失败")
        self.assertEqual(self.client.session["itinerary_assistant_new"], old)
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 302, result.context and result.context["form"].errors)
        self.assertTrue(MultiDayPlan.objects.filter(owner=self.user).exists())
        self.assertNotIn("itinerary_assistant_new", self.client.session)

    def test_closed_booking_reports_venue_date_and_remedy(self):
        museum = Place.objects.get(code="CS-REAL-21")
        origin = Place.objects.get(code=ORIGIN)
        response = self.client.post(reverse("planning:multiday_create"), {
            "name": "闭馆预约", "start_date": "2026-11-28", "end_date": "2026-11-30",
            "origin": origin.pk, "lodging": origin.pk, "budget": "10000",
            "depart": "07:00", "deadline": "22:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "candidates": [museum.pk], "required": [museum.pk],
            "reservation_text": "2026-11-30 长沙博物馆",
            "request_key": "c7dbe587-852e-4c16-bbd3-21c5987d6826",
        })
        for text in ("长沙博物馆", "2026-11-30", "周一", "闭馆", "更换预约日期", "取消必去"):
            self.assertContains(response, text)
        self.assertFalse(MultiDayPlan.objects.exists())

    def test_reported_ten_day_case_spreads_three_real_places(self):
        origin = Place.objects.get(code=ORIGIN)
        candidates = list(Place.objects.filter(code__in=("CS-REAL-08", "CS-REAL-10", "CS-REAL-32")))
        response = self.client.post(reverse("planning:multiday_create"), {
            "name": "十天三景点分配", "start_date": "2026-11-14", "end_date": "2026-11-23",
            "origin": origin.pk, "lodging": origin.pk, "budget": "10000",
            "depart": "07:00", "deadline": "22:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "candidates": [place.pk for place in candidates], "required": [place.pk for place in candidates],
            "request_key": "b0f3ac3d-78a4-41b7-bdf5-3a198f63ea95",
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertEqual(len(plan.days), 10)
        self.assertEqual(sum(bool(day["order"]) for day in plan.days), 3)
        self.assertEqual(sum(not day["order"] for day in plan.days), 7)
        self.assertEqual(sorted(code for day in plan.days for code in day["order"]),
                         sorted(place.code for place in candidates))
        self.assertTrue(all(day["result"]["formally_passed"] for day in plan.days))
        self.assertTrue(all(day["result"]["finish_sod"] <= day["deadline_sod"] for day in plan.days))
        self.assertEqual(sum(day["result"]["cumulative_ticket_cents"] for day in plan.days), 12000)

    def test_missing_calendar_data_names_the_blocking_place(self):
        world = Place.objects.get(code="CS-REAL-01")
        origin = Place.objects.get(code=ORIGIN)
        response = self.client.post(reverse("planning:multiday_create"), {
            "name": "待核实开放时间", "start_date": "2026-11-12", "end_date": "2026-11-13",
            "origin": origin.pk, "lodging": origin.pk, "budget": "1000",
            "depart": "07:00", "deadline": "22:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "candidates": [world.pk], "required": [world.pk],
            "request_key": "c7dbe587-852e-4c16-bbd3-21c5987d68ca",
        })
        self.assertContains(response, "长沙世界之窗")
        self.assertContains(response, "缺少已核实的开放时间资料")
        self.assertFalse(MultiDayPlan.objects.exists())

    def test_plan_and_adopt_dated_days_with_one_overnight_base(self):
        places = {place.code: place for place in Place.objects.filter(
            code__in=[ORIGIN, "CS-REAL-01", "CS-REAL-10", "CS-REAL-32"],
        )}
        url = reverse("planning:multiday_create")
        data = {
            "name": "长沙三日自驾",
            "start_date": "2026-11-14", "end_date": "2026-11-16",
            "origin": places[ORIGIN].pk, "lodging": places["CS-REAL-01"].pk,
            "depart": "07:00", "deadline": "19:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "budget": "100", "candidates": [places["CS-REAL-10"].pk, places["CS-REAL-32"].pk],
            "required": [places["CS-REAL-10"].pk, places["CS-REAL-32"].pk],
            "request_key": "d335638b-99b9-4e10-95fd-a4bbd65cc8f3",
        }
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 302, result.context and result.context["form"].errors)
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertEqual([day["date"] for day in plan.days], ["2026-11-14", "2026-11-15", "2026-11-16"])
        self.assertEqual(
            [(day["origin_code"], day["destination_code"]) for day in plan.days],
            [(ORIGIN, "CS-REAL-01"), ("CS-REAL-01", "CS-REAL-01"), ("CS-REAL-01", ORIGIN)],
        )
        self.assertEqual(sorted(code for day in plan.days for code in day["order"]), ["CS-REAL-10", "CS-REAL-32"])
        self.assertEqual(sum(bool(day["order"]) for day in plan.days), 2)
        self.assertLessEqual(sum(day["result"]["cumulative_ticket_cents"] for day in plan.days), 10000)
        self.assertEqual(self.client.post(url, data).url, result.url)
        self.assertFalse(Trip.objects.filter(multiday=plan).exists())

        adoption = reverse("planning:multiday_adopt", args=[plan.pk])
        self.assertRedirects(self.client.post(adoption), result.url)
        self.assertRedirects(self.client.post(adoption), result.url)
        days = list(plan.daily_trips.order_by("trip_date"))
        self.assertEqual(len(days), 3)
        self.assertTrue(all(trip.is_startable() for trip in days))
        self.assertEqual(sum(trip.current_condition.budget_cents for trip in days), plan.budget_cents)
        self.assertEqual(days[0].day_destination.code, "CS-REAL-01")
        self.assertEqual(days[1].current_condition.origin.code, "CS-REAL-01")
        self.assertEqual(days[2].day_destination.code, ORIGIN)

        first = days[0]
        response = self.client.get(reverse("execution:map_data", args=[first.pk]))
        self.assertIn("CS-REAL-01", [point["code"] for point in response.json()["payload"]["points"]])
        for daily in (days[0], days[-1]):
            workbench = self.client.get(reverse("maps:trip_map_data", args=[daily.pk])).json()["payload"]
            codes = {point["code"] for point in workbench["points"] + workbench["unlocatable"]}
            self.assertIn("CS-REAL-01", codes)
            self.assertIn(ORIGIN, codes)
            self.assertTrue(set(daily.adopted_plan.order) <= codes)
        self.assertNotContains(self.client.get(reverse("execution:detail", args=[first.pk])), "分享路线")
        self.assertEqual(self.client.get(reverse("sharing:publish_preview", args=[first.pk])).status_code, 400)
        self.client.post(reverse("execution:start", args=[first.pk]), {
            "expected_revision": first.revision, "request_key": "multiday-first-start",
        })
        first.refresh_from_db()
        self.assertEqual(first.status, "in_progress")
        self.client.post(reverse("execution:start", args=[days[1].pk]), {
            "expected_revision": days[1].revision, "request_key": "multiday-second-start",
        })
        days[1].refresh_from_db()
        self.assertEqual(days[1].status, "not_started")
        response = self.client.post(reverse("planning:multiday_delete", args=[plan.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertTrue(MultiDayPlan.objects.filter(pk=plan.pk).exists())

    def test_nine_day_route_respects_exact_booking_date(self):
        museum = Place.objects.get(code=ROUTE_TODAY[0])
        park = Place.objects.get(code=ROUTE_TODAY[1])
        origin = Place.objects.get(code=ORIGIN)
        response = self.client.post(reverse("planning:multiday_create"), {
            "name": "十一月长沙自驾",
            "start_date": "2026-11-14", "end_date": "2026-11-22",
            "origin": origin.pk, "lodging": origin.pk, "budget": "100",
            "depart": "07:00", "deadline": "19:00", "daily_depart": "09:00", "daily_deadline": "18:00",
            "candidates": [museum.pk, park.pk], "required": [museum.pk],
            "reservation_text": f"2026-11-15 {museum.name}",
            "request_key": "802af8cd-977b-4a53-85f4-b2d1f30a006a",
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        plan = MultiDayPlan.objects.get(owner=self.user)
        self.assertEqual(len(plan.days), 9)
        self.assertEqual([day["date"] for day in plan.days if museum.code in day["order"]], ["2026-11-15"])
        self.assertEqual(plan.days[-1]["destination_code"], origin.code)
        self.assertRedirects(self.client.post(reverse("planning:multiday_adopt", args=[plan.pk])), response.url)
        self.assertEqual(plan.daily_trips.count(), 9)
        self.assertRedirects(
            self.client.post(reverse("planning:multiday_delete", args=[plan.pk])), reverse("planning:trip_list"),
        )
        self.assertFalse(MultiDayPlan.objects.filter(pk=plan.pk).exists())
        self.assertFalse(Trip.objects.filter(multiday=plan).exists())
