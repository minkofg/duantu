"""Assistant generation uses unlocked snapshots and rejects stale submissions."""
from threading import Event, Thread
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, transaction
from django.db.models import F
from django.test import Client, TransactionTestCase, TestCase
from django.urls import reverse

from catalog.models import CatalogState, Place
from routesearch.engine import Engine
from . import assistant_plans, calc_adapter, services
from .errors import InvalidInput
from .models import ConditionVersion, GenerationRequest, IdempotencyRecord, MultiDayPlan, Preview, SearchRun, Trip
from .test_realdata_business import ORIGIN, ROUTE_TODAY, V8ImportedCatalogMixin


class GenerationConcurrencyTests(V8ImportedCatalogMixin, TransactionTestCase):
    def seed(self, mode):
        values = {
            "trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00",
            "deadline": "18:00", "budget_yuan": "100", "candidate_codes": list(ROUTE_TODAY),
            "must_visit_codes": [], "reservation_codes": [ROUTE_TODAY[0]],
        }
        trip = None
        if mode == "existing":
            trip = Trip.objects.create(owner=self.user, trip_date=values["trip_date"])
            day, payload = assistant_plans.condition_input(values)
            services.confirm_conditions(user=self.user, trip=trip, expected_revision=trip.revision,
                                        data=payload, trip_date=day)
        key = f"itinerary_assistant_{trip.pk if trip else 'new'}"
        state = {"values": values, "revision": trip.revision if trip else None, "assisted": True}
        if mode == "multiday":
            state["multiday"] = {"departure_date": "2026-10-31", "return_date": "2026-11-01",
                                 "lodging_code": ORIGIN, "reservation_lines": [f"2026-10-31 {ROUTE_TODAY[0]}"]}
        session = self.client.session
        session[key] = state
        session.save()
        url = reverse("planning:assistant_trip", args=[trip.pk]) if trip else reverse("planning:assistant")
        page = self.client.get(url)
        self.assertTrue(page.context["can_generate"], page.context["missing"])
        return trip, key, url, {"action": "generate", "request_key": page.context["form_key"],
                               "draft_version": page.context["draft_version"]}

    def counts(self):
        return tuple(model.objects.count() for model in (Trip, MultiDayPlan, ConditionVersion, SearchRun, Preview))

    def overlap(self, mode, mutation):
        trip, session_key, url, payload = self.seed(mode)
        before = self.counts()
        other = Client()
        other.cookies = self.client.cookies.copy()
        entered, release = Event(), Event()
        responses, errors, atomic, snapshot_atomic = [], [], [], []
        original = Engine.run
        build_snapshot = calc_adapter.build_snapshot

        def snapshot(**kwargs):
            snapshot_atomic.append(transaction.get_connection().in_atomic_block)
            return build_snapshot(**kwargs)

        def gated(engine):
            atomic.append(transaction.get_connection().in_atomic_block)
            if entered.is_set():
                return original(engine)
            entered.set()
            if not release.wait(15):
                raise AssertionError("concurrent writer did not finish")
            return original(engine)

        def generate():
            close_old_connections()
            try:
                responses.append(other.post(url, payload))
            except BaseException as error:
                errors.append(error)
            finally:
                close_old_connections()

        with patch.object(Engine, "run", gated), patch.object(calc_adapter, "build_snapshot", snapshot):
            thread = Thread(target=generate)
            thread.start()
            try:
                self.assertTrue(entered.wait(15), errors)
                self.assertEqual(atomic, [False], "GA must run outside every atomic block")
                self.assertTrue(snapshot_atomic)
                self.assertFalse(any(snapshot_atomic), "snapshot reads must also run outside atomic blocks")
                self.assertEqual(self.counts(), before, "search must not pre-create business rows")
                if mutation == "draft":
                    winner = self.client.post(url, {**payload, "action": "card_remove_place",
                                                  "request_key": uuid4().hex, "place_code": ROUTE_TODAY[0]})
                    self.assertEqual(winner.status_code, 302)
                elif mutation == "revision":
                    services.update_trip_basics(trip=trip, expected_revision=trip.revision,
                                                name="并发修改", trip_date=trip.trip_date)
                elif mutation == "status":
                    Trip.objects.filter(pk=trip.pk).update(status="finished", revision=F("revision") + 1)
                elif mutation == "catalog":
                    CatalogState.objects.update(revision=F("revision") + 1)
                elif mutation == "replay":
                    winner = self.client.post(url, payload)
                    self.assertEqual(winner.status_code, 302)
                    winner_counts = self.counts()
            finally:
                release.set()
                thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        response = responses[0]
        if mutation == "replay":
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, winner.url)
            self.assertEqual(self.counts(), winner_counts)
        elif mutation:
            self.assertEqual(response.status_code, 302)
            self.assertFalse(response.wsgi_request.session.modified)
            response = other.get(response.url)
            self.assertRegex(response.context["error"], "冲突|已更新|状态已变化")
            self.assertFalse(response.wsgi_request.session.modified)
            self.assertEqual(self.counts(), before, "rejected search must leave no orphan business rows")
            self.assertNotIn("pending", self.client.session[session_key])
        else:
            self.assertEqual(response.status_code, 302)
            if mode == "new":
                created = Trip.objects.get(owner=self.user)
                self.assertTrue(IdempotencyRecord.objects.filter(
                    owner=self.user, scope=f"ga:{created.pk}", key=f"assistant-{payload['request_key']}"
                ).exists(), "the GA request must retain its original idempotency receipt")
            after = self.counts()
            with patch.object(Engine, "run", side_effect=AssertionError("replay must not search")):
                replay = self.client.post(url, payload)
            self.assertEqual(replay.status_code, 302)
            self.assertEqual(replay.url, response.url)
            self.assertEqual(self.counts(), after)

    def test_new_search_and_replay(self):
        self.overlap("new", None)

    def test_existing_search_and_replay(self):
        self.overlap("existing", None)

    def test_t19_existing_preview_clears_query_attachments_only_after_success(self):
        trip, key, url, payload = self.seed("existing")
        session = self.client.session
        state = session[key]
        state.update(query_results=[{"place": {"code": "OLD", "name": "旧查询"}, "ticket": 100}],
                     attachments={"trip_ids": [trip.pk]},
                     chat_turns=[{"user": "查票", "reply": "旧查询门票1元。", "query_reply": "旧查询门票1元。"}])
        session[key] = state
        session.save()
        with patch("planning.assistant_plans.stage_preview", side_effect=InvalidInput("测试预览失败")):
            failed = self.client.post(url, payload)
        self.assertEqual(failed.status_code, 302)
        failed = self.client.get(failed.url)
        self.assertIn("测试预览失败", failed.context["error"])
        self.assertEqual(self.client.session[key], state)
        result = self.client.post(url, payload)
        self.assertEqual(result.status_code, 302)
        after = self.client.session[key]
        self.assertIn("pending", after)
        self.assertNotIn("query_results", after)
        self.assertNotIn("trip_ids", after.get("attachments", {}))
        self.assertEqual(after["chat_turns"], state["chat_turns"])

    def test_multiday_search_and_replay(self):
        self.overlap("multiday", None)

    def test_new_draft_conflict(self):
        self.overlap("new", "draft")

    def test_existing_draft_conflict(self):
        self.overlap("existing", "draft")

    def test_multiday_draft_conflict(self):
        self.overlap("multiday", "draft")

    def test_existing_revision_conflict(self):
        self.overlap("existing", "revision")

    def test_existing_status_conflict(self):
        self.overlap("existing", "status")

    def test_new_catalog_conflict(self):
        self.overlap("new", "catalog")

    def test_existing_catalog_conflict(self):
        self.overlap("existing", "catalog")

    def test_multiday_catalog_conflict(self):
        self.overlap("multiday", "catalog")

    def test_new_concurrent_replay(self):
        self.overlap("new", "replay")

    def test_existing_concurrent_replay(self):
        self.overlap("existing", "replay")

    def test_multiday_concurrent_replay(self):
        self.overlap("multiday", "replay")


class GenerationConflictMessagesTests(V8ImportedCatalogMixin, TestCase):
    def test_new_search_error_preserves_warning_result_and_request_audit(self):
        session = self.client.session
        session["itinerary_assistant_new"] = {
            "revision": None, "assisted": True,
            "values": {"trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00",
                       "deadline": "18:00", "budget_yuan": "100", "candidate_codes": [ROUTE_TODAY[1]]},
        }
        session.save()
        url = reverse("planning:assistant")
        page = self.client.get(url)
        with patch("planning.search_services.run_measured_search", side_effect=InvalidInput("搜索暂不可用")):
            result = self.client.post(url, {"action": "generate", "request_key": page.context["form_key"],
                                           "draft_version": page.context["draft_version"]})
        trip = Trip.objects.get(owner=self.user)
        self.assertRedirects(result, reverse("planning:guided_result", args=[trip.pk]))
        self.assertEqual([str(item) for item in result.wsgi_request._messages], ["搜索暂不可用"])
        self.assertEqual(ConditionVersion.objects.filter(trip=trip).count(), 1)
        self.assertFalse(SearchRun.objects.exists())
        self.assertFalse(Preview.objects.exists())
        record = GenerationRequest.objects.get(trip=trip)
        self.assertNotEqual(record.status, "processing")

    def test_lodging_overlap_card_remains_removable(self):
        for required in ([], [ROUTE_TODAY[1]]):
            with self.subTest(required=required):
                session = self.client.session
                session["itinerary_assistant_new"] = {
                    "revision": None, "assisted": True,
                    "values": {"trip_date": "2026-10-31", "origin_code": ORIGIN, "depart": "09:00",
                               "deadline": "18:00", "budget_yuan": "100", "candidate_codes": list(ROUTE_TODAY),
                               "must_visit_codes": required, "reservation_codes": [ROUTE_TODAY[0]]},
                    "multiday": {"departure_date": "2026-10-31", "return_date": "2026-11-01",
                                 "lodging_code": ROUTE_TODAY[1],
                                 "reservation_lines": [f"2026-10-31 {ROUTE_TODAY[0]}"]},
                }
                session.save()
                url = reverse("planning:assistant")
                page = self.client.get(url)
                self.assertFalse(page.context["can_generate"])
                self.assertContains(page, f'value="{ROUTE_TODAY[1]}"')
                name = Place.objects.get(code=ROUTE_TODAY[1]).name
                self.assertIn(name, page.context["plan_reply"])
                self.assertIn("移除", page.context["plan_reply"])
                result = self.client.post(url, {"action": "card_remove_place", "place_code": ROUTE_TODAY[1],
                                               "request_key": page.context["form_key"],
                                               "draft_version": page.context["draft_version"]})
                self.assertEqual(result.status_code, 302)
                refreshed = self.client.get(url)
                self.assertTrue(refreshed.context["can_generate"], refreshed.context["missing"])
                self.assertNotIn(ROUTE_TODAY[1], refreshed.context["values"]["candidate_codes"])

    def test_optional_booking_conflicts_do_not_suggest_cancelling_required(self):
        museum = Place.objects.get(code="CS-REAL-21")
        origin = Place.objects.get(code=ORIGIN)
        for day, depart, deadline in (("2026-11-30", "09:00", "18:00"), ("2026-11-29", "20:00", "21:00")):
            for required in ([], [museum.pk]):
                with self.subTest(day=day, required=required):
                    result = self.client.post(reverse("planning:multiday_create"), {
                        "name": "预约冲突", "start_date": "2026-11-29", "end_date": "2026-11-30",
                        "origin": origin.pk, "lodging": origin.pk, "budget": "10000",
                        "depart": depart, "deadline": deadline, "daily_depart": depart, "daily_deadline": deadline,
                        "candidates": [museum.pk], "required": required,
                        "reservation_text": f"{day} {museum.code}", "request_key": uuid4().hex,
                    })
                    self.assertContains(result, museum.name)
                    self.assertContains(result, "取消必去" if required else "取消该预约")
                    if not required:
                        self.assertNotContains(result, "取消必去")
                    self.assertFalse(MultiDayPlan.objects.exists())
