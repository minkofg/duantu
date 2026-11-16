from __future__ import annotations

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
from planning.models import ConditionVersion, PlanKind, SearchRun, SearchStatus, Trip

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V6_PREVIEW = DOCS / "REAL-DS-CS-2026-10-30.6-review-catalog导入预览.json"
V6_KEY = "REAL-DS-CS/2026-10-30.6-review"
ORIGIN = "CS-START-PRESET-01"
ROUTE_A = ("CS-REAL-25", "CS-REAL-30")
ROUTE_B = ("CS-REAL-26", "CS-REAL-27", "CS-REAL-28")
ENABLE_CODES = (ORIGIN, *ROUTE_A, *ROUTE_B)


class RealBusinessV6Tests(TestCase):
    """Import v6 through the production command, then exercise real Django HTTP paths in test DB."""

    @classmethod
    def setUpTestData(cls):
        cls.User = get_user_model()

    def setUp(self):
        if not V6_PREVIEW.exists():
            self.fail(f"missing current v6 catalog preview: {V6_PREVIEW}")
        call_command("import_real_catalog", path=str(V6_PREVIEW), apply=True, stdout=StringIO())
        self.admin_user = self.User.objects.create_superuser(
            username=f"v6-admin-{uuid4().hex[:8]}",
            email="v6-admin@example.test",
            password="Test-only-pass-2026",
        )
        for code in ENABLE_CODES:
            self._enable_through_admin(code)
        self.user = self.User.objects.create_user(
            username=f"v6-planner-{uuid4().hex[:8]}",
            password="Test-only-pass-2026",
        )
        self.client = Client()
        self.client.force_login(self.user)
        dataset = CatalogDataset.objects.get(key=V6_KEY)
        self.assertFalse(dataset.planning_ready)
        self.assertFalse(
            Place.objects.filter(dataset=dataset, is_enabled=True).exclude(code__in=ENABLE_CODES).exists()
        )

    def _enable_through_admin(self, code: str) -> Place:
        place = Place.objects.get(code=code)
        place_admin = admin.site._registry[Place]
        form = PlaceAdminForm(
            data={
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
            },
            instance=place,
        )
        self.assertTrue(form.is_valid(), form.errors)
        request = RequestFactory().post(f"/admin/catalog/place/{place.pk}/change/")
        request.user = self.admin_user
        before = CatalogState.current()
        with transaction.atomic():
            changed = form.save(commit=False)
            place_admin.save_model(request, changed, form, change=True)
            place_admin.save_related(request, form, formsets=[], change=True)
        place.refresh_from_db()
        self.assertTrue(place.is_enabled)
        self.assertTrue(place.planning_allowed)
        self.assertEqual(place.verification_status, "verified")
        self.assertGreater(CatalogState.current(), before)
        return place

    def _add_candidates(self, codes, must):
        for code in codes:
            response = self.client.post(reverse("planning:candidates"), {"action": "add", "place_code": code})
            self.assertEqual(response.status_code, 302)
        for code in must:
            response = self.client.post(reverse("planning:candidates"), {"action": "toggle_must", "place_code": code})
            self.assertEqual(response.status_code, 302)

    def _trip(self, name: str) -> Trip:
        response = self.client.post(
            reverse("planning:trip_create"),
            {"name": f"{name}-{uuid4().hex[:6]}", "trip_date": "2026-10-30"},
        )
        self.assertEqual(response.status_code, 302)
        return Trip.objects.filter(owner=self.user).latest("pk")

    def _condition_payload(self, trip: Trip, route, *, interest: str):
        return {
            "expected_revision": str(trip.revision),
            "origin_code": ORIGIN,
            "depart": "09:00:00",
            "deadline": "18:00:00",
            "budget_yuan": "100.00",
            "interest_tags": [interest],
            "rest_start": ["09:00:00"],
            "rest_end": ["09:30:00"],
            "rest_node_codes": [ORIGIN],
            # These are explicit test-user statements, not live venue reservations.
            "reservation_codes": list(route),
        }

    def _confirm(self, trip: Trip, route, *, interest: str) -> ConditionVersion:
        trip.refresh_from_db()
        payload = self._condition_payload(trip, route, interest=interest)
        review = self.client.post(reverse("planning:review_conditions", args=[trip.pk]), payload)
        self.assertEqual(review.status_code, 200, getattr(review, "context", None))
        self.assertEqual(review.context["pending_payload"]["rest_node_codes"], [ORIGIN])
        trip.refresh_from_db()
        payload["expected_revision"] = str(trip.revision)
        confirm = self.client.post(reverse("planning:confirm_conditions", args=[trip.pk]), payload)
        self.assertEqual(confirm.status_code, 302)
        trip.refresh_from_db()
        condition = trip.current_condition
        self.assertEqual(condition.trip_date.isoformat(), "2026-10-30")
        self.assertEqual(condition.reservation_statements["date"], "2026-10-30")
        self.assertEqual(condition.reservation_statements["places"], list(route))
        self.assertEqual(list(condition.rest_node_codes), [ORIGIN])
        return condition

    def _manual_preview(self, trip: Trip, order):
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:create_preview", args=[trip.pk]),
            {"expected_revision": str(trip.revision), "order": list(order)},
        )
        self.assertEqual(response.status_code, 302)
        return trip.previews.order_by("-pk").first()

    def _ga(self, trip: Trip, key: str) -> SearchRun:
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {
                "expected_revision": str(trip.revision),
                "request_key": key,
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
        return SearchRun.objects.get(trip=trip, request_key=key)

    def _verify_adopt(self, trip: Trip, run: SearchRun, key: str):
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:adopt", args=[trip.pk]),
            {"preview_id": run.preview_id, "expected_revision": str(trip.revision), "request_key": key},
        )
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        plan = trip.adopted_plan
        self.assertIsNotNone(plan)
        self.assertEqual(plan.kind, PlanKind.ADOPTED)
        self.assertTrue(plan.result_snapshot["formally_passed"])
        self.assertEqual(plan.condition_version.trip_date.isoformat(), "2026-10-30")
        return plan

    def _route_evidence(self, label: str, trip: Trip, manual, run: SearchRun, plan):
        result = manual.result_snapshot
        evidence = {
            "route": label,
            "date": trip.trip_date.isoformat(),
            "order": manual.order,
            "start_sod": result["timeline_start_sod"],
            "finish_sod": result["finish_sod"],
            "return_sod": result["return_sod"],
            "drive_seconds": result["total_drive_seconds"],
            "visit_seconds": result["total_visit_seconds"],
            "rest_seconds": result["total_rest_seconds"],
            "ticket_cents": result["paid_total_cents"],
            "interest_score": result["interest_score"],
            "must_visit_satisfied_ids": result["must_visit_satisfied_ids"],
            "conflict_codes": [item["code"] for item in result["conflicts"]],
            "ga_status": run.status,
            "ga_stop_reason": run.stop_reason,
            "ga_counts": run.counts,
            "adopted_plan_id": plan.pk,
            "adopted_formally_passed": plan.result_snapshot["formally_passed"],
        }
        print("V6_REALDATA_ROUTE " + json.dumps(evidence, ensure_ascii=False, sort_keys=True))

    def test_http_route_yuelu_mountain_and_jiandu_import_to_ga_and_adoption(self):
        route = ROUTE_A
        self._add_candidates(route, must=route)
        trip = self._trip("v6科技与简牍")
        workbench = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(workbench.status_code, 200)
        self.assertContains(workbench, 'name="rest_node_codes"')
        self.assertContains(workbench, "许可未知")
        condition = self._confirm(trip, route, interest="红色文化")
        self.assertEqual(condition.interest_tags, ["红色文化"])

        # Source metadata was consumed by import_real_catalog and is used by production date resolution.
        yuelu = Place.objects.get(code="CS-REAL-30").latest_version()
        self.assertEqual(yuelu.requires_reservation_status, "known")
        self.assertEqual(yuelu.ticket_status, "known")
        self.assertEqual(yuelu.source_metadata["version"]["last_entry_status"], "unknown")
        yuelu_input = yuelu.source_metadata["provenance"]["window_resolution_input"]
        self.assertEqual(yuelu_input["weekday_windows"][0]["start_date"], "2026-10-30")
        self.assertEqual(yuelu_input["weekday_windows"][0]["end_date"], "2026-10-30")

        manual = self._manual_preview(trip, ["CS-REAL-30", "CS-REAL-25"])
        self.assertTrue(manual.result_snapshot["formally_passed"])
        self.assertGreater(manual.result_snapshot["interest_score"], 0)
        self.assertLess(manual.result_snapshot["return_sod"], 22 * 3600)
        self.assertEqual(manual.result_snapshot["window_resolutions"]["CS-REAL-30"]["last_entry_status"], "unknown")
        self.assertEqual(manual.result_snapshot["must_visit_satisfied_ids"], list(route))
        rest_segment = next(row for row in manual.result_snapshot["segments"] if row["kind"] == "rest")
        self.assertEqual(rest_segment["node_id"], ORIGIN)
        self.assertEqual(manual.result_snapshot["conflicts"], [])

        run = self._ga(trip, "v6-yuelu-ga")
        self.assertEqual(run.status, SearchStatus.SUCCEEDED)
        self.assertIsNotNone(run.preview)
        self.assertEqual(run.input_snapshot["date"], "2026-10-30")
        self.assertEqual(run.input_snapshot["interest_tags"], ["红色文化"])
        self.assertEqual(set(run.input_snapshot["must_visit_ids"]), set(route))
        self.assertEqual(run.input_snapshot["reservation_ids"], list(route))
        self.assertEqual(run.counts["final_verifications"], 1)
        self.assertGreater(run.counts["calculations"], 0)
        plan = self._verify_adopt(trip, run, "v6-yuelu-adopt")
        self.assertEqual(plan.result_snapshot["window_resolutions"]["CS-REAL-30"]["last_entry_status"], "unknown")
        self.assertEqual(Place.objects.get(code="CS-REAL-25").latest_version().requires_reservation_status, "unknown")
        self._route_evidence("yuelu-mountain+jiandu", trip, manual, run, plan)

    def test_http_route_art_museums_import_to_ga_and_adoption(self):
        route = ROUTE_B
        self._add_candidates(route, must=route)
        trip = self._trip("v6视觉艺术")
        condition = self._confirm(trip, route, interest="艺术")
        self.assertEqual(condition.interest_tags, ["艺术"])

        li_version = Place.objects.get(code="CS-REAL-27").latest_version()
        xie_version = Place.objects.get(code="CS-REAL-28").latest_version()
        self.assertEqual(li_version.requires_reservation_status, "unknown")
        self.assertEqual(xie_version.requires_reservation_status, "unknown")
        self.assertEqual(li_version.source_metadata["provenance"]["window_resolution_input"]["weekday_windows"][0]["start_date"], "2026-10-30")
        self.assertEqual(xie_version.source_metadata["version"]["last_entry_status"], "known")

        order = ["CS-REAL-26", "CS-REAL-27", "CS-REAL-28"]
        manual = self._manual_preview(trip, order)
        self.assertTrue(manual.result_snapshot["formally_passed"])
        self.assertGreater(manual.result_snapshot["interest_score"], 0)
        self.assertEqual(manual.result_snapshot["must_visit_satisfied_ids"], list(route))
        self.assertEqual(manual.result_snapshot["conflicts"], [])
        rest_segment = next(row for row in manual.result_snapshot["segments"] if row["kind"] == "rest")
        self.assertEqual(rest_segment["node_id"], ORIGIN)

        run = self._ga(trip, "v6-art-ga")
        self.assertEqual(run.status, SearchStatus.SUCCEEDED)
        self.assertIsNotNone(run.preview)
        self.assertEqual(run.input_snapshot["date"], "2026-10-30")
        self.assertEqual(run.input_snapshot["interest_tags"], ["艺术"])
        self.assertEqual(set(run.input_snapshot["must_visit_ids"]), set(route))
        self.assertEqual(run.input_snapshot["reservation_ids"], list(route))
        self.assertEqual(run.counts["final_verifications"], 1)
        plan = self._verify_adopt(trip, run, "v6-art-adopt")
        self.assertTrue(plan.result_snapshot["formally_passed"])
        self._route_evidence("hunan-art+li-zijian+xie-zilong", trip, manual, run, plan)

