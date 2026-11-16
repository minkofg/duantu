from datetime import date
import threading
import time

from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase
from django.urls import reverse

from .assistant_turn import normalize_decision
from .idempotency import run_idempotent
from .models import IdempotencyRecord, Trip
from .testutils import T2TestCase
from .test_realdata_business_v8 import ORIGIN, V8ImportedCatalogMixin


class BookingDateRoleTests(SimpleTestCase):
    context = {"today": "2026-11-13", "conditions": {"trip_date": "2026-11-14"},
               "multiday": {"departure_date": "2026-11-14", "return_date": "2026-11-16"}}

    def test_booking_date_cannot_replace_the_explicit_travel_dates(self):
        messages = (
            "11月14日到11月16日在长沙自驾，湖南美术馆必去，我已经预约了11月15日的湖南美术馆。",
            "不对，出发日期是11月14日，返程是11月16日，11月15日只是湖南美术馆的预约日期，其他不变。",
            "出发日期2026-11-14，返程日期2026-11-16，已预约的日期是2026-11-15。",
        )
        for message in messages:
            for model_date in ("2026-11-14", "2026-11-15"):
                with self.subTest(message=message, model_date=model_date):
                    result = normalize_decision({"tool": "explain_multiday_request", "arguments": {
                        "departure_date": model_date, "return_date": "2026-11-16",
                        "reservation_lines": ["2026-11-15 CS-REAL-26"],
                    }}, message=message, context=self.context)["arguments"]
                    self.assertEqual(result["departure_date"], "2026-11-14")
                    self.assertEqual(result["return_date"], "2026-11-16")
                    self.assertEqual(result["reservation_lines"], ["2026-11-15 CS-REAL-26"])

    def test_booking_only_update_keeps_the_accepted_departure(self):
        result = normalize_decision({"tool": "explain_multiday_request", "arguments": {
            "departure_date": "2026-11-15", "return_date": "2026-11-16",
            "reservation_lines": ["2026-11-15 CS-REAL-26"],
        }}, message="我已经预约了11月15日的湖南美术馆", context=self.context)["arguments"]
        self.assertNotIn("departure_date", result)
        self.assertNotIn("trip_date", result)
        self.assertEqual(result["reservation_lines"], ["2026-11-15 CS-REAL-26"])


class AdoptedWorkbenchMapTests(T2TestCase):
    def test_adopted_route_remains_on_workbench_map_after_draft_is_cleared(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=(), budget="100")
        self.assertEqual(self.adopt(trip, self.latest_preview(trip).pk).status_code, 302)
        Trip.objects.filter(pk=trip.pk).update(reference_order=[])
        trip.plans.filter(kind="draft").update(order=[])
        trip.refresh_from_db()
        payload = self.client.get(reverse("maps:trip_map_data", args=[trip.pk])).json()["payload"]
        codes = {row["code"] for row in [*payload["points"], *payload["unlocatable"]]}
        self.assertEqual(codes, {"SYN-O0", "SYN-A", "SYN-B"})
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        panel = page.context["map_panel"]["payload"]
        self.assertEqual({row["code"] for row in [*panel["points"], *panel["unlocatable"]]}, codes)


class IdempotentWriteRaceTests(TransactionTestCase):
    def test_three_connections_replay_one_result_without_lock_errors(self):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_user("qa-write-race", password=None)
        for round_index in range(3):
            gate = threading.Barrier(3)
            results, errors = [], []

            def worker():
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("PRAGMA busy_timeout=2000")
                    def prepare():
                        gate.wait(timeout=10)
                    def save(_):
                        Trip.objects.count()  # Real read-before-write upgrade window.
                        time.sleep(.05)
                        trip = Trip.objects.create(owner=user, name="race", trip_date=date(2026, 11, 14))
                        return {"id": trip.pk}
                    result, _ = run_idempotent(owner=user, scope="qa-write-race", key=str(round_index),
                        payload={"round": round_index}, prepare=prepare, action=save)
                    results.append(result["id"])
                except Exception as error:
                    errors.append(repr(error))
                finally:
                    connection.close()

            threads = [threading.Thread(target=worker) for _ in range(3)]
            for thread in threads: thread.start()
            for thread in threads: thread.join(timeout=15)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertFalse(errors, errors)
            self.assertEqual(len(results), 3)
            self.assertEqual(len(set(results)), 1)
        self.assertEqual(Trip.objects.filter(owner=user).count(), 3)
        self.assertEqual(IdempotencyRecord.objects.filter(owner=user, scope="qa-write-race").count(), 3)


class MultiDayHttpRaceTests(V8ImportedCatalogMixin, TransactionTestCase):
    def data(self):
        from catalog.models import Place
        origin = Place.objects.get(code=ORIGIN)
        park = Place.objects.get(code="CS-REAL-32")
        return {"name": "三连接跨日提交", "start_date": "2026-11-14", "end_date": "2026-11-16",
                "origin": origin.pk, "lodging": origin.pk, "budget": "100",
                "depart": "07:00", "deadline": "22:00", "daily_depart": "09:00", "daily_deadline": "18:00",
                "candidates": [park.pk], "request_key": "3f0f0ad1-6525-48ee-9c8d-f910163659f2"}

    def test_three_http_submissions_all_resolve_to_one_plan(self):
        from django.test import Client
        from .models import MultiDayPlan
        from .test_concurrency import run_parallel
        clients = [Client() for _ in range(3)]
        for client in clients: client.force_login(self.user)
        data = self.data()
        results, errors = run_parallel([lambda c=c: c.post(reverse("planning:multiday_create"), data) for c in clients])
        self.assertFalse(any(errors), errors)
        self.assertEqual([response.status_code for response in results], [302, 302, 302])
        self.assertEqual(len({response.url for response in results}), 1)
        self.assertEqual(MultiDayPlan.objects.filter(owner=self.user).count(), 1)

    def test_external_write_lock_is_a_structured_busy_response(self):
        import sqlite3
        from .models import MultiDayPlan
        data = self.data()
        blocker = sqlite3.connect(str(connection.settings_dict["NAME"]), timeout=.3)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            blocker.execute("UPDATE catalog_catalogstate SET revision=revision")
            with connection.cursor() as cursor: cursor.execute("PRAGMA busy_timeout=300")
            response = self.client.post(reverse("planning:multiday_create"), data)
        finally:
            blocker.rollback()
            blocker.close()
            with connection.cursor() as cursor: cursor.execute("PRAGMA busy_timeout=20000")
        self.assertContains(response, "STORAGE_BUSY", status_code=409)
        self.assertFalse(MultiDayPlan.objects.filter(owner=self.user).exists())
