from __future__ import annotations

import copy
import json
from io import StringIO
from pathlib import Path
from uuid import uuid4

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from catalog.admin import PlaceAdminForm
from catalog.models import CatalogDataset, CatalogState, Place, PlaceVersion
from planning import calc_adapter
from planning.models import ConditionVersion, PlanKind, SearchRun, SearchStatus, Trip

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V5_PREVIEW = DOCS / "REAL-DS-CS-2026-10-30.5-review-catalog导入预览.json"
ORIGIN = "CS-START-PRESET-01"
ROUTE_CODES = ("CS-REAL-04", "CS-REAL-21", "CS-REAL-23")
ENABLE_CODES = (ORIGIN, "CS-REAL-01", *ROUTE_CODES, "CS-REAL-24")


class RealBusinessV5Tests(TestCase):
    """True Django import, maintenance, conditions, calc, GA, adoption and date rules."""

    @classmethod
    def setUpTestData(cls):
        cls.User = get_user_model()

    def setUp(self):
        if not V5_PREVIEW.exists():
            self.fail(f"missing current v5 preview: {V5_PREVIEW}")
        call_command("import_real_catalog", path=str(V5_PREVIEW), apply=True, stdout=StringIO())
        self.admin_user = self.User.objects.create_superuser(
            username=f"catalog-admin-{uuid4().hex[:8]}",
            email="catalog-admin@example.test",
            password="Test-only-pass-2026",
        )
        for code in ENABLE_CODES:
            self._enable_through_admin(code)
        self.user = self.User.objects.create_user(
            username=f"planner-{uuid4().hex[:8]}",
            password="Test-only-pass-2026",
        )
        self.client = Client()
        self.client.force_login(self.user)
        dataset = CatalogDataset.objects.get(key="REAL-DS-CS/2026-10-30.5-review")
        self.assertFalse(dataset.planning_ready)
        self.assertFalse(Place.objects.filter(dataset=dataset, is_enabled=True).exclude(code__in=ENABLE_CODES).exists())

    def _enable_through_admin(self, code: str) -> Place:
        """Enable one test-only member through the same registered Place admin form/save hooks."""
        place = Place.objects.get(code=code)
        admin_site = admin.site._registry[Place]
        data = {
            "code": place.code,
            "name": place.name,
            "kind": place.kind,
            "summary": place.summary,
            "is_enabled": "on",
            "dataset": str(place.dataset_id or ""),
            "verification_status": "verified",
            "planning_allowed": "on",
            "latitude": "" if place.latitude is None else str(place.latitude),
            "longitude": "" if place.longitude is None else str(place.longitude),
            "coordinate_status": place.coordinate_status,
            "coordinate_source_name": place.coordinate_source_name,
            "coordinate_source_url": place.coordinate_source_url,
            "coordinate_source_date": "" if place.coordinate_source_date is None else str(place.coordinate_source_date),
            "tags": [str(value) for value in place.tags.values_list("pk", flat=True)],
        }
        form = PlaceAdminForm(data=data, instance=place)
        self.assertTrue(form.is_valid(), form.errors)
        request = RequestFactory().post(f"/admin/catalog/place/{place.pk}/change/")
        request.user = self.admin_user
        before = CatalogState.current()
        with transaction.atomic():
            changed = form.save(commit=False)
            admin_site.save_model(request, changed, form, change=True)
            admin_site.save_related(request, form, formsets=[], change=True)
        place.refresh_from_db()
        self.assertTrue(place.is_enabled)
        self.assertTrue(place.planning_allowed)
        self.assertEqual(place.verification_status, "verified")
        self.assertGreater(CatalogState.current(), before)
        return place

    def _add_candidates(self, codes, must=()):
        for code in codes:
            response = self.client.post(
                reverse("planning:candidates"),
                {"action": "add", "place_code": code},
            )
            self.assertEqual(response.status_code, 302)
        for code in must:
            response = self.client.post(
                reverse("planning:candidates"),
                {"action": "toggle_must", "place_code": code},
            )
            self.assertEqual(response.status_code, 302)

    def _new_trip(self, name: str, day: str) -> Trip:
        response = self.client.post(
            reverse("planning:trip_create"),
            {"name": name, "trip_date": day},
        )
        self.assertEqual(response.status_code, 302)
        return Trip.objects.filter(owner=self.user, name=name).latest("pk")

    def _condition_data(self, trip: Trip, *, reservations=(), rest_nodes=(ORIGIN,), budget="100.00", tags=("历史",)) -> dict:
        return {
            "expected_revision": str(trip.revision),
            "origin_code": ORIGIN,
            "depart": "09:00:00",
            "deadline": "18:00:00",
            "budget_yuan": budget,
            "interest_tags": list(tags),
            "rest_start": ["09:00:00"],
            "rest_end": ["09:30:00"],
            "rest_node_codes": list(rest_nodes),
            "reservation_codes": list(reservations),
        }

    def _confirm_conditions(self, trip: Trip, *, reservations=(), rest_nodes=(ORIGIN,), budget="100.00", tags=("历史",)) -> ConditionVersion:
        trip.refresh_from_db()
        payload = self._condition_data(
            trip,
            reservations=reservations,
            rest_nodes=rest_nodes,
            budget=budget,
            tags=tags,
        )
        review = self.client.post(reverse("planning:review_conditions", args=[trip.pk]), payload)
        self.assertEqual(review.status_code, 200, getattr(review, "context", None))
        self.assertEqual(review.context["pending_payload"]["rest_node_codes"], list(rest_nodes))
        trip.refresh_from_db()
        payload["expected_revision"] = str(trip.revision)
        confirmed = self.client.post(reverse("planning:confirm_conditions", args=[trip.pk]), payload)
        self.assertEqual(confirmed.status_code, 302)
        trip.refresh_from_db()
        condition = trip.current_condition
        self.assertEqual(condition.trip_date.isoformat(), trip.trip_date.isoformat())
        self.assertEqual(list(condition.rest_node_codes), list(rest_nodes))
        return condition

    def _manual_preview(self, trip: Trip, order) -> object:
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:create_preview", args=[trip.pk]),
            {"expected_revision": str(trip.revision), "order": list(order)},
        )
        self.assertEqual(response.status_code, 302)
        return trip.previews.order_by("-pk").first()

    def _ga_search(self, trip: Trip, request_key: str) -> SearchRun:
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {
                "expected_revision": str(trip.revision),
                "request_key": request_key,
                "population": "8",
                "elites": "2",
                "tournament_size": "3",
                "crossover_rate": "0.8",
                "mutation_rate": "0.2",
                "max_generations": "4",
                "max_submissions": "40",
                "wall_clock_limit_seconds": "5",
                "seed": "20261030",
            },
        )
        self.assertEqual(response.status_code, 302)
        return SearchRun.objects.get(trip=trip, request_key=request_key)

    def test_http_manual_ga_and_adoption_share_booking_and_rest_rules(self):
        self._add_candidates(ROUTE_CODES, must=("CS-REAL-21", "CS-REAL-23"))
        trip = self._new_trip("v5真实业务路径", "2026-10-30")
        workbench = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(workbench.status_code, 200)
        self.assertContains(workbench, 'name="rest_node_codes"')
        self.assertContains(workbench, "许可未知")
        order = ["CS-REAL-23", "CS-REAL-21", "CS-REAL-04"]

        # Unknown/required reservations fail, while the visit-only unknown rest permission does not.
        condition_unconfirmed = self._confirm_conditions(trip, reservations=(), rest_nodes=(ORIGIN,))
        preview_unconfirmed = self._manual_preview(trip, order)
        conflicts = preview_unconfirmed.result_snapshot["conflicts"]
        conflict_codes = {item["code"] for item in conflicts}
        self.assertFalse(preview_unconfirmed.result_snapshot["formally_passed"])
        self.assertIn("RESERVATION_NOT_CONFIRMED", conflict_codes)
        self.assertIn("PLACE_RULES_UNKNOWN", conflict_codes)
        self.assertNotIn("REST_PERMISSION_UNKNOWN", conflict_codes)
        self.assertEqual(condition_unconfirmed.reservation_statements["date"], "2026-10-30")
        unbooked_run = self._ga_search(trip, "v5-unbooked-ga")
        self.assertEqual(unbooked_run.status, SearchStatus.NO_FEASIBLE)
        self.assertIsNone(unbooked_run.preview)
        self.assertIn("RESERVATION_NOT_CONFIRMED", {item["code"] for item in unbooked_run.best_result["conflicts"]})
        self.assertIn("PLACE_RULES_UNKNOWN", {item["code"] for item in unbooked_run.best_result["conflicts"]})

        # Selecting an explicitly unknown rest point produces a request-level conflict.
        bookings = ("CS-REAL-04", "CS-REAL-21", "CS-REAL-23")
        condition_unknown_rest = self._confirm_conditions(trip, reservations=bookings, rest_nodes=("CS-REAL-23",))
        preview_unknown_rest = self._manual_preview(trip, order)
        conflicts = preview_unknown_rest.result_snapshot["conflicts"]
        self.assertFalse(preview_unknown_rest.result_snapshot["formally_passed"])
        unknown_rest = next(item for item in conflicts if item["code"] == "REST_PERMISSION_UNKNOWN")
        self.assertIn("许可未知", unknown_rest["message"])
        self.assertNotIn("REST_PERMISSION_DENIED", {item["code"] for item in conflicts})
        source_version_23 = Place.objects.get(code="CS-REAL-23").latest_version()
        self.assertEqual(source_version_23.rest_allowed_status, "unknown")
        self.assertEqual(condition_unknown_rest.rest_node_codes, ["CS-REAL-23"])
        unknown_rest_run = self._ga_search(trip, "v5-unknown-rest-ga")
        self.assertEqual(unknown_rest_run.status, SearchStatus.NO_FEASIBLE)
        self.assertIsNone(unknown_rest_run.preview)
        self.assertIn("REST_PERMISSION_UNKNOWN", {item["code"] for item in unknown_rest_run.best_result["conflicts"]})

        # With all user booking statements bound to this date and rest fixed at the known origin,
        # the same unknown-permission attraction can be visited and the itinerary calculates.
        condition = self._confirm_conditions(trip, reservations=bookings, rest_nodes=(ORIGIN,))
        preview = self._manual_preview(trip, order)
        self.assertTrue(preview.result_snapshot["formally_passed"])
        self.assertGreater(preview.result_snapshot["interest_score"], 0)
        self.assertIn("CS-REAL-21", preview.result_snapshot["must_visit_satisfied_ids"])
        self.assertIn("CS-REAL-23", preview.result_snapshot["must_visit_satisfied_ids"])
        rest_segment = next(item for item in preview.result_snapshot["segments"] if item["kind"] == "rest")
        self.assertEqual(rest_segment["node_id"], ORIGIN)
        self.assertEqual(condition.reservation_statements["date"], "2026-10-30")
        self.assertEqual(condition.reservation_statements["places"], list(bookings))

        # Run the production pure-GA service from the HTTP request, then adopt through its real endpoint.
        run = self._ga_search(trip, "v5-live-ga")
        self.assertEqual(run.status, "succeeded")
        self.assertIsNotNone(run.preview)
        self.assertEqual(run.input_snapshot["interest_tags"], ["历史"])
        self.assertEqual(run.input_snapshot["must_visit_ids"], ["CS-REAL-21", "CS-REAL-23"])
        self.assertEqual(run.input_snapshot["rest_intervals"], [{"start_sod": 32400, "end_sod": 34200, "label": "固定休息"}])
        self.assertEqual(run.input_snapshot["window_resolutions"]["CS-REAL-21"]["applicable_date"], "2026-10-30")
        self.assertEqual(run.counts["final_verifications"], 1)
        self.assertGreater(run.counts["calculations"], 0)
        self.assertGreater(run.preview.result_snapshot["interest_score"], 0)

        route_evidence = {
            "route_order": preview.order,
            "start_sod": preview.result_snapshot["timeline_start_sod"],
            "finish_sod": preview.result_snapshot["finish_sod"],
            "return_sod": preview.result_snapshot["return_sod"],
            "drive_seconds": preview.result_snapshot["total_drive_seconds"],
            "visit_seconds": preview.result_snapshot["total_visit_seconds"],
            "rest_seconds": preview.result_snapshot["total_rest_seconds"],
            "ticket_cents": preview.result_snapshot["paid_total_cents"],
            "interest_score": preview.result_snapshot["interest_score"],
            "conflict_codes": [item["code"] for item in preview.result_snapshot["conflicts"]],
            "must_visit_satisfied_ids": preview.result_snapshot["must_visit_satisfied_ids"],
            "formally_passed": preview.result_snapshot["formally_passed"],
            "ga_status": run.status,
            "ga_stop_reason": run.stop_reason,
            "ga_first_feasible_submission": run.first_feasible_submission,
            "ga_counts": run.counts,
        }
        print("REALDATA_ROUTE_EVIDENCE " + json.dumps(route_evidence, ensure_ascii=False, sort_keys=True))

        trip.refresh_from_db()
        adopted = self.client.post(
            reverse("planning:adopt", args=[trip.pk]),
            {"preview_id": run.preview_id, "expected_revision": str(trip.revision), "request_key": "v5-live-adopt"},
        )
        self.assertEqual(adopted.status_code, 302)
        trip.refresh_from_db()
        plan = trip.adopted_plan
        self.assertIsNotNone(plan)
        self.assertEqual(plan.kind, PlanKind.ADOPTED)
        self.assertTrue(plan.result_snapshot["formally_passed"])
        self.assertEqual(plan.result_snapshot["window_resolutions"]["CS-REAL-23"]["applicable_date"], "2026-10-30")
        # The unknown source rest state remains unknown after user confirmation and adoption.
        self.assertEqual(Place.objects.get(code="CS-REAL-23").latest_version().rest_allowed_status, "unknown")

    def test_yuelu_october_and_november_use_same_source_version_without_rewriting_history(self):
        self._add_candidates(("CS-REAL-24",), must=("CS-REAL-24",))
        trip = self._new_trip("岳麓书院日期档", "2026-10-30")
        condition_oct = self._confirm_conditions(trip, reservations=("CS-REAL-24",), rest_nodes=(ORIGIN,))
        snapshot_oct = calc_adapter.build_snapshot(condition=condition_oct, order=["CS-REAL-24"])
        oct_node = next(node for node in snapshot_oct.nodes if node.node_id == "CS-REAL-24")
        oct_window = snapshot_oct.window_resolutions["CS-REAL-24"]
        self.assertEqual(oct_node.open_windows[0].end_sod, 18 * 3600)
        self.assertEqual(oct_node.last_entry_sod, 17 * 3600 + 40 * 60)
        self.assertEqual(oct_window["last_sale_sod"], 17 * 3600 + 30 * 60)
        oct_version_id = snapshot_oct.used_versions["CS-REAL-24"]
        place_version = PlaceVersion.objects.get(pk=oct_version_id)
        immutable_source = copy.deepcopy(place_version.source_metadata)
        oct_preview = self._manual_preview(trip, ["CS-REAL-24"])
        self.assertTrue(oct_preview.result_snapshot["formally_passed"])
        oct_preview_snapshot = copy.deepcopy(oct_preview.result_snapshot)

        # Changing Trip basics does not rewrite the old confirmed condition or its saved preview.
        trip.refresh_from_db()
        changed = self.client.post(
            reverse("planning:update_basics", args=[trip.pk]),
            {"expected_revision": str(trip.revision), "name": trip.name, "trip_date": "2026-11-15"},
        )
        self.assertEqual(changed.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.trip_date.isoformat(), "2026-10-30")
        stale_preview = self._manual_preview(trip, ["CS-REAL-24"])
        self.assertFalse(stale_preview.result_snapshot["formally_passed"])
        stale_codes = {item["code"] for item in stale_preview.result_snapshot["conflicts"]}
        self.assertIn("CONDITION_DATE_STALE", stale_codes)
        reserved, is_stale = calc_adapter.reservation_codes(trip.current_condition, "2026-11-15")
        self.assertTrue(is_stale)
        self.assertEqual(reserved, ())

        condition_nov = self._confirm_conditions(trip, reservations=("CS-REAL-24",), rest_nodes=(ORIGIN,))
        self.assertEqual(condition_nov.trip_date.isoformat(), "2026-11-15")
        snapshot_nov = calc_adapter.build_snapshot(condition=condition_nov, order=["CS-REAL-24"])
        nov_node = next(node for node in snapshot_nov.nodes if node.node_id == "CS-REAL-24")
        nov_window = snapshot_nov.window_resolutions["CS-REAL-24"]
        self.assertEqual(nov_node.open_windows[0].end_sod, 17 * 3600 + 30 * 60)
        self.assertEqual(nov_node.last_entry_sod, 17 * 3600 + 10 * 60)
        self.assertEqual(nov_window["last_sale_sod"], 17 * 3600)
        self.assertEqual(snapshot_nov.used_versions["CS-REAL-24"], oct_version_id)
        nov_preview = self._manual_preview(trip, ["CS-REAL-24"])
        self.assertTrue(nov_preview.result_snapshot["formally_passed"])
        self.assertEqual(nov_preview.result_snapshot["window_resolutions"]["CS-REAL-24"]["applicable_date"], "2026-11-15")

        old_condition = ConditionVersion.objects.get(pk=condition_oct.pk)
        self.assertEqual(old_condition.trip_date.isoformat(), "2026-10-30")
        oct_preview.refresh_from_db()
        self.assertEqual(oct_preview.result_snapshot, oct_preview_snapshot)
        place_version.refresh_from_db()
        self.assertEqual(place_version.source_metadata, immutable_source)
        self.assertEqual(Place.objects.get(code="CS-REAL-24").versions.count(), 1)

    def test_cs01_weekday_rules_run_in_production_snapshot_and_expire_outside_event(self):
        source_version = Place.objects.get(code="CS-REAL-01").latest_version()
        rules = source_version.source_metadata["provenance"]["window_resolution_input"]["weekday_windows"]
        self.assertEqual(len(rules), 2)
        self.assertEqual({tuple(rule["weekdays"]) for rule in rules}, {(1, 2, 3, 4), (5, 6, 7)})

        self._add_candidates(("CS-REAL-01",), must=("CS-REAL-01",))
        trip = self._new_trip("世界之窗weekday档", "2026-10-12")
        condition_mon = self._confirm_conditions(trip, reservations=(), rest_nodes=(ORIGIN,), budget="300.00", tags=("主题娱乐",))
        snapshot_mon = calc_adapter.build_snapshot(condition=condition_mon, order=["CS-REAL-01"])
        node_mon = next(node for node in snapshot_mon.nodes if node.node_id == "CS-REAL-01")
        self.assertEqual(node_mon.open_windows[0].end_sod, 22 * 3600)
        self.assertEqual(node_mon.last_entry_sod, 21 * 3600)
        self.assertEqual(snapshot_mon.window_resolutions["CS-REAL-01"]["applicable_date"], "2026-10-12")
        preview_mon = self._manual_preview(trip, ["CS-REAL-01"])
        self.assertTrue(preview_mon.result_snapshot["formally_passed"])

        self._change_date(trip, "2026-10-30")
        stale = self._manual_preview(trip, ["CS-REAL-01"])
        self.assertFalse(stale.result_snapshot["formally_passed"])
        self.assertIn("CONDITION_DATE_STALE", {item["code"] for item in stale.result_snapshot["conflicts"]})
        condition_fri = self._confirm_conditions(trip, reservations=(), rest_nodes=(ORIGIN,), budget="300.00", tags=("主题娱乐",))
        snapshot_fri = calc_adapter.build_snapshot(condition=condition_fri, order=["CS-REAL-01"])
        node_fri = next(node for node in snapshot_fri.nodes if node.node_id == "CS-REAL-01")
        self.assertEqual(node_fri.open_windows[0].end_sod, 22 * 3600 + 30 * 60)
        self.assertEqual(node_fri.last_entry_sod, 21 * 3600 + 30 * 60)
        self.assertTrue(self._manual_preview(trip, ["CS-REAL-01"]).result_snapshot["formally_passed"])

        self._change_date(trip, "2026-11-09")
        condition_outside = self._confirm_conditions(trip, reservations=(), rest_nodes=(ORIGIN,), budget="300.00", tags=("主题娱乐",))
        snapshot_outside = calc_adapter.build_snapshot(condition=condition_outside, order=["CS-REAL-01"])
        node_outside = next(node for node in snapshot_outside.nodes if node.node_id == "CS-REAL-01")
        self.assertEqual(node_outside.open_windows, ())
        self.assertEqual(snapshot_outside.window_resolutions["CS-REAL-01"]["status"], "pending_source")
        outside_preview = self._manual_preview(trip, ["CS-REAL-01"])
        self.assertFalse(outside_preview.result_snapshot["formally_passed"])
        self.assertIn("DATE_WINDOW_PENDING", {item["code"] for item in outside_preview.result_snapshot["conflicts"]})
        self.assertEqual(Place.objects.get(code="CS-REAL-01").versions.count(), 1)

    def _change_date(self, trip: Trip, day: str) -> None:
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:update_basics", args=[trip.pk]),
            {"expected_revision": str(trip.revision), "name": trip.name, "trip_date": day},
        )
        self.assertEqual(response.status_code, 302)
