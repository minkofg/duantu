from unittest.mock import Mock

from django.test import TestCase
from django.urls import reverse

from catalog.models import Place
from .models import MultiDayPlan, Trip
from .test_realdata_business_v8 import ORIGIN, ROUTE_TODAY, V8ImportedCatalogMixin


class MultiDayPlanningTests(V8ImportedCatalogMixin, TestCase):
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
        assistant = reverse("planning:assistant_trip", args=[first.pk])
        page = self.client.get(assistant)
        with self.settings(ITINERARY_ASSISTANT_PROVIDER=Mock(return_value={
            "tool": "revise_trip", "arguments": {"trip_date": "2026-11-15"},
        })):
            amended = self.client.post(assistant, {
                "action": "message", "request_key": page.context["request_keys"]["message"],
                "draft_version": page.context["draft_version"], "message": "把这一天改到2026-11-15",
            })
        self.assertContains(amended, "每日日期随跨日行程固定。")
        from . import services
        from .errors import InvalidInput
        with self.assertRaisesMessage(InvalidInput, "每日日期随跨日行程固定。"):
            services.confirm_conditions(user=self.user, trip=first, expected_revision=first.revision,
                                        data={}, trip_date=days[1].trip_date)
        self.assertEqual(list(plan.daily_trips.order_by("trip_date").values_list("pk", "trip_date")),
                         [(day.pk, day.trip_date) for day in days])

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
