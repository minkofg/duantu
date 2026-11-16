from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.db import transaction
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from catalog.admin import PlaceAdminForm
from catalog.models import CatalogDataset, CatalogState, Place
from planning.models import CandidateEntry
from planning.models import PlanKind, SearchRun, SearchStatus, Trip

DOCS = (Path(__file__).resolve().parents[1] / 'docs/实施/T6-准备阶段')
V7_PREVIEW = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json"
V7_STATS = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-字段缺项与规划统计.json"
V7_KEY = "REAL-DS-CS/2026-10-31.7.1-review"
ORIGIN = "CS-START-PRESET-01"
ROUTE_TODAY = ("CS-REAL-26", "CS-REAL-32")
ROUTE_SUNDAY = ("CS-REAL-25", "CS-REAL-28")
ENABLE_CODES = (ORIGIN, *json.loads(V7_STATS.read_text(encoding="utf-8"))["field_calculable_codes_on_source_date"])
TEST_PASSWORD = "V8-Test-Only-Password"


class V8ImportedCatalogMixin:
    def setUp(self):
        super().setUp()
        if not V7_PREVIEW.exists():
            self.fail(f"missing current v7 catalog preview: {V7_PREVIEW}")
        if not V7_STATS.exists():
            self.fail(f"missing current v7 field statistics: {V7_STATS}")
        self.User = get_user_model()
        call_command("import_real_catalog", path=str(V7_PREVIEW), apply=True)
        self.admin_user = self.User.objects.create_superuser(
            username=f"v7-admin-{uuid4().hex[:8]}",
            email="v7-admin@example.test",
            password=TEST_PASSWORD,
        )
        for code in ENABLE_CODES:
            self._enable_through_admin(code)
        self.user = self.User.objects.create_user(
            username=f"v7-planner-{uuid4().hex[:8]}",
            password=TEST_PASSWORD,
        )
        self.client = Client()
        self.client.force_login(self.user)
        dataset = CatalogDataset.objects.get(key=V7_KEY)
        self.assertFalse(dataset.planning_ready)
        self.assertFalse(
            Place.objects.filter(dataset=dataset, is_enabled=True).exclude(code__in=ENABLE_CODES).exists()
        )
        park = Place.objects.get(code="CS-REAL-32")
        self.assertEqual(park.coordinate_status, "verified")
        self.assertEqual(park.longitude, 112.995)
        self.assertEqual(park.latitude, 28.2180555556)
        park_position = park.latest_version().source_metadata["provenance"]["position"]
        self.assertEqual(park_position["crs"], "WGS84")
        self.assertFalse(park_position["entrance_verified"])
        self.assertEqual(park.latest_version().source_metadata["input_version"], V7_KEY)
        island = Place.objects.get(code="CS-REAL-29")
        self.assertFalse(island.is_enabled)
        self.assertFalse(island.planning_allowed)
        island_source = island.latest_version().source_metadata["provenance"]["self_drive_eligibility"]
        self.assertEqual(island_source["status"], "excluded")
        self.assertNotIn("CS-REAL-31", ENABLE_CODES)
        self.assertIn("CS-REAL-32", ENABLE_CODES)
        duplicate = Place.objects.get(code="CS-REAL-31")
        self.assertFalse(duplicate.is_enabled)
        self.assertFalse(duplicate.planning_allowed)
        duplicate_provenance = duplicate.latest_version().source_metadata["provenance"]["duplicate_identity"]
        self.assertEqual(duplicate_provenance["status"], "duplicate")
        self.assertEqual(duplicate_provenance["duplicate_of"], "CS-REAL-04")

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

    def _trip(self, name: str, date_value: str) -> Trip:
        response = self.client.post(
            reverse("planning:trip_create"),
            {"name": f"{name}-{uuid4().hex[:6]}", "trip_date": date_value},
        )
        self.assertEqual(response.status_code, 302)
        return Trip.objects.filter(owner=self.user).latest("pk")

    def _condition_payload(self, trip: Trip, route, *, interest: str, reservation_codes=None):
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
            "reservation_codes": list(route if reservation_codes is None else reservation_codes),
        }

    def _confirm(self, trip: Trip, route, *, interest: str, reservation_codes=None):
        trip.refresh_from_db()
        payload = self._condition_payload(trip, route, interest=interest, reservation_codes=reservation_codes)
        review = self.client.post(reverse("planning:review_conditions", args=[trip.pk]), payload)
        self.assertEqual(review.status_code, 200, getattr(review, "context", None))
        self.assertEqual(review.context["pending_payload"]["rest_node_codes"], [ORIGIN])
        trip.refresh_from_db()
        payload["expected_revision"] = str(trip.revision)
        confirm = self.client.post(reverse("planning:confirm_conditions", args=[trip.pk]), payload)
        self.assertEqual(confirm.status_code, 302)
        trip.refresh_from_db()
        condition = trip.current_condition
        self.assertEqual(condition.trip_date.isoformat(), trip.trip_date.isoformat())
        self.assertEqual(condition.reservation_statements["date"], trip.trip_date.isoformat())
        expected_reservations = list(route if reservation_codes is None else reservation_codes)
        self.assertEqual(condition.reservation_statements["places"], expected_reservations)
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
                "seed": "20261031",
            },
        )
        self.assertEqual(response.status_code, 302)
        return SearchRun.objects.get(trip=trip, request_key=key)

    def _adopt(self, trip: Trip, run: SearchRun, key: str):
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
        return plan

    def _assert_passing_route(self, *, route, date_value, interest, route_key, reservation_codes=None):
        self._add_candidates(route, must=route)
        trip = self._trip(route_key, date_value)
        self.assertEqual(self.client.get(reverse("planning:trip_detail", args=[trip.pk])).status_code, 200)
        self._confirm(trip, route, interest=interest, reservation_codes=reservation_codes)

        imported_versions = {code: Place.objects.get(code=code).latest_version() for code in route}
        for version in imported_versions.values():
            raw_rule = version.source_metadata["provenance"]["window_resolution_input"]
            self.assertIn(raw_rule["schedule_scope"], {"weekly_regular", "daily_regular"})
            self.assertNotIn("start_date", raw_rule["weekday_windows"][0])
            self.assertNotIn("end_date", raw_rule["weekday_windows"][0])

        manual = self._manual_preview(trip, list(route))
        self.assertTrue(manual.result_snapshot["formally_passed"], manual.result_snapshot["conflicts"])
        self.assertGreater(manual.result_snapshot["interest_score"], 0)
        self.assertEqual(set(manual.result_snapshot["must_visit_satisfied_ids"]), set(route))
        self.assertEqual(manual.result_snapshot["conflicts"], [])
        self.assertEqual(manual.result_snapshot["window_resolutions"][route[0]]["applicable_date"], date_value)
        rest_segment = next(row for row in manual.result_snapshot["segments"] if row["kind"] == "rest")
        self.assertEqual(rest_segment["node_id"], ORIGIN)

        run = self._ga(trip, f"{route_key}-ga")
        self.assertEqual(run.status, SearchStatus.SUCCEEDED)
        self.assertIsNotNone(run.preview)
        self.assertEqual(run.input_snapshot["date"], date_value)
        self.assertEqual(run.input_snapshot["interest_tags"], [interest])
        self.assertEqual(set(run.input_snapshot["must_visit_ids"]), set(route))
        self.assertEqual(set(run.input_snapshot["reservation_ids"]), set(route if reservation_codes is None else reservation_codes))
        self.assertEqual(run.counts["final_verifications"], 1)
        self.assertGreater(run.counts["calculations"], 0)
        plan = self._adopt(trip, run, f"{route_key}-adopt")
        self.assertEqual(plan.condition_version.trip_date.isoformat(), date_value)
        result = manual.result_snapshot
        evidence = {
            "date": date_value,
            "order": manual.order,
            "start_sod": result["timeline_start_sod"],
            "finish_sod": result["finish_sod"],
            "return_sod": result["return_sod"],
            "drive_seconds": result["total_drive_seconds"],
            "visit_seconds": result["total_visit_seconds"],
            "rest_seconds": result["total_rest_seconds"],
            "ticket_cents": result["paid_total_cents"],
            "interest_score": result["interest_score"],
            "conflict_codes": [item["code"] for item in result["conflicts"]],
            "ga_status": run.status,
            "ga_stop_reason": run.stop_reason,
            "ga_counts": run.counts,
            "adopted_plan_id": plan.pk,
            "adopted_formally_passed": plan.result_snapshot["formally_passed"],
            "reservation_test_input": "explicit test-user statements, not online bookings",
        }
        print("V8_REALDATA_ROUTE " + json.dumps(evidence, ensure_ascii=False, sort_keys=True))
        return trip


class RealDataV8BusinessTests(V8ImportedCatalogMixin, TestCase):
    """Actual catalog import, maintenance enablement, HTTP planning, GA and adoption in test DB."""

    def test_today_route_hunan_art_and_distinct_martyrs_park(self):
        route = ROUTE_TODAY
        trip = self._assert_passing_route(
            route=route,
            date_value="2026-10-31",
            interest="艺术",
            route_key="v71-today-hunan-art-martyrs-park",
            reservation_codes=["CS-REAL-26"],
        )
        art_resolution = Place.objects.get(code="CS-REAL-26").latest_version().source_metadata
        self.assertEqual(art_resolution["provenance"]["window_applicable_date"], "2026-10-31")
        self.assertEqual(trip.current_condition.reservation_statements["date"], "2026-10-31")
        park = Place.objects.get(code="CS-REAL-32").latest_version()
        self.assertEqual(park.requires_reservation_status, "known")
        self.assertFalse(park.requires_reservation)
        duplicate = Place.objects.get(code="CS-REAL-31").latest_version()
        self.assertEqual(duplicate.source_metadata["provenance"]["duplicate_identity"]["duplicate_of"], "CS-REAL-04")

    def test_sunday_route_jiandu_and_xie_zilong_re_resolves_imported_weekly_sources(self):
        route = ROUTE_SUNDAY
        trip = self._assert_passing_route(
            route=route,
            date_value="2026-11-01",
            interest="艺术",
            route_key="v71-sunday-jiandu-xie-zilong",
        )
        self.assertEqual(trip.current_condition.reservation_statements["date"], "2026-11-01")
        xie = Place.objects.get(code="CS-REAL-28").latest_version()
        self.assertEqual(xie.source_metadata["provenance"]["window_applicable_date"], "2026-10-31")
        self.assertEqual(xie.source_metadata["provenance"]["window_resolution_input"]["schedule_scope"], "weekly_regular")

    def test_closed_monday_and_expired_limited_activity_are_blocked(self):
        self._add_candidates(["CS-REAL-26"], must=["CS-REAL-26"])
        trip = self._trip("v7-monday-closed", "2026-11-02")
        self._confirm(trip, ["CS-REAL-26"], interest="艺术")
        monday_preview = self._manual_preview(trip, ["CS-REAL-26"])
        monday_result = monday_preview.result_snapshot
        self.assertFalse(monday_result["formally_passed"])
        monday_codes = {row["code"] for row in monday_result["conflicts"]}
        self.assertIn("PLACE_CLOSED_ON_DATE", monday_codes)

        self._add_candidates(["CS-REAL-01"], must=["CS-REAL-01"])
        trip = self._trip("v7-activity-expired", "2026-11-15")
        self._confirm(trip, ["CS-REAL-01"], interest="历史")
        expired_preview = self._manual_preview(trip, ["CS-REAL-01"])
        expired_result = expired_preview.result_snapshot
        self.assertFalse(expired_result["formally_passed"])
        expired_codes = {row["code"] for row in expired_result["conflicts"]}
        self.assertIn("DATE_WINDOW_PENDING", expired_codes)
        self.assertEqual(expired_result["window_resolutions"]["CS-REAL-01"]["status"], "pending_source")

    def test_official_one_day_closure_blocks_in_imported_business_catalog(self):
        route = ["CS-REAL-28"]
        self._add_candidates(route, must=route)
        place = Place.objects.get(code="CS-REAL-28")
        version = place.latest_version()
        self.assertEqual(version.closure_rules["closed_dates"], ["2026-10-08"])
        trip = self._trip("v7-xpm-official-day-closure", "2026-10-08")
        self._confirm(trip, route, interest="艺术")
        preview = self._manual_preview(trip, route)
        self.assertFalse(preview.result_snapshot["formally_passed"])
        self.assertIn("PLACE_CLOSED_ON_DATE", {item["code"] for item in preview.result_snapshot["conflicts"]})

    def test_unknown_reservation_for_existing_unique_member_still_needs_confirmation(self):
        route = ["CS-REAL-25"]
        self._add_candidates(route, must=route)
        trip = self._trip("v71-jiandu-reservation-unknown", "2026-10-31")
        self._confirm(trip, route, interest="历史", reservation_codes=[])
        preview = self._manual_preview(trip, route)
        self.assertFalse(preview.result_snapshot["formally_passed"])
        codes = {row["code"] for row in preview.result_snapshot["conflicts"]}
        self.assertIn("PLACE_RULES_UNKNOWN", codes)


    def test_enabled_real_sources_are_visible_on_public_and_candidate_pages(self):
        home = self.client.get(reverse("home"))
        self.assertEqual(home.status_code, 200)
        home_text = home.content.decode("utf-8")
        self.assertIn(reverse("catalog:place_list") + "#sources", home_text)
        self.assertNotIn("SYN-DS-T0/1.0.0", home_text)

        guide = self.client.get(reverse("guide"))
        guide_text = guide.content.decode("utf-8")
        self.assertEqual(guide.status_code, 200)
        self.assertIn(reverse("planning:assistant"), guide_text)
        self.assertIn("游览和支出记录按需填写", guide_text)
        self.assertNotIn("六步流程", guide_text)

        listing = self.client.get(reverse("catalog:place_list"))
        listing_text = listing.content.decode("utf-8")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.context["rows"]), 20)
        self.assertTrue(all(not row["place"].is_synthetic for row in listing.context["rows"]))
        self.assertIn('id="sources"', listing_text)

        detail = self.client.get(reverse("catalog:place_detail", args=["CS-REAL-32"]))
        detail_text = detail.content.decode("utf-8")
        self.assertIn("https://www.wikidata.org/wiki/Q15909796", detail_text)
        self.assertEqual(detail.status_code, 200)
        point = detail.context["map_panel"]["payload"]["points"][0]
        self.assertEqual(point["coordinate_system"], "WGS84")
        self.assertFalse(point["entrance_verified"])
        version = detail.context["latest_version"]
        self.assertEqual(version.duration_source_kind, "engineering_parameter")
        self.assertTrue(detail.context["version_rows"][0]["ticket_source_url"])
        self.assertTrue(detail.context["latest_legs"])
        self.assertNotIn(V7_KEY, detail_text)

        candidates = self.client.get(reverse("planning:candidates"))
        candidate_text = candidates.content.decode("utf-8")
        self.assertIn("湖南美术馆", candidate_text)
        self.assertIn("湖南烈士公园", candidate_text)
        self.assertEqual(candidates.status_code, 200)

    def test_enabled_place_map_endpoint_exposes_source_reference_not_duplicate(self):
        map_response = self.client.get(reverse("maps:place_map_data", args=["CS-REAL-32"]))
        self.assertEqual(map_response.status_code, 200)
        payload = map_response.json()["payload"]
        self.assertEqual(len(payload["points"]), 1)
        point = payload["points"][0]
        self.assertEqual(point["code"], "CS-REAL-32")
        self.assertEqual(point["coordinate_system"], "WGS84")
        self.assertFalse(point["entrance_verified"])
        self.assertEqual(point["coordinate_source_url"], "https://www.wikidata.org/wiki/Q15909796")

        duplicate_response = self.client.get(reverse("maps:place_map_data", args=["CS-REAL-31"]))
        self.assertEqual(duplicate_response.status_code, 404)

        place_page = self.client.get(reverse("catalog:place_detail", args=["CS-REAL-32"]))
        self.assertEqual(place_page.status_code, 200)
        self.assertIn("map_panel", place_page.context)
        self.assertEqual(place_page.context["map_panel"]["payload"]["points"][0]["code"], "CS-REAL-32")

    def test_old_synthetic_candidates_are_preserved_but_real_trip_does_not_mix_them(self):
        from planning.errors import InvalidInput
        from planning.services import parse_condition_input

        synthetic_dataset = CatalogDataset.objects.create(
            key="SYN-V8-MIX-TEST",
            title="合成隔离测试组",
            is_synthetic=True,
            planning_ready=True,
        )
        synthetic = Place.objects.create(
            code="SYN-V8-MIX-01",
            name="合成隔离测试景点",
            kind="attraction",
            is_synthetic=True,
            dataset=synthetic_dataset,
            is_enabled=True,
            verification_status="synthetic_fixture",
            planning_allowed=True,
        )
        real = Place.objects.get(code="CS-REAL-26")
        CandidateEntry.objects.create(owner=self.user, place=real)
        CandidateEntry.objects.create(owner=self.user, place=synthetic)

        trip = self._trip("v8-dataset-scope", "2026-10-31")
        workbench = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(workbench.status_code, 200)
        self.assertEqual(workbench.context["selected_origin"], ORIGIN)
        self.assertEqual([place.code for place in workbench.context["candidate_places"]], ["CS-REAL-26"])
        self.assertEqual(workbench.context["other_dataset_candidate_count"], 1)
        self.assertTrue(CandidateEntry.objects.filter(owner=self.user, place=synthetic).exists())

        with self.assertRaisesMessage(InvalidInput, "同一行程只能使用一个资料组"):
            parse_condition_input(
                trip=trip,
                data={
                    "origin_code": ORIGIN,
                    "depart_sod": 9 * 3600,
                    "deadline_sod": 18 * 3600,
                    "budget_cents": 10000,
                    "interest_tags": ["艺术"],
                    "rest_intervals": [],
                    "rest_node_codes": [],
                    "candidate_codes": ["CS-REAL-26", synthetic.code],
                    "must_visit_codes": [],
                    "reservation_codes": [],
                },
            )


class RealDataV8BrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    """Drive the real local browser UI against Django's isolated live test database."""

    def test_edge_browser_user_flow_today_from_login_to_adoption(self):
        output_dir = Path(os.environ.get(
            "CODEX_V8_BROWSER_OUTPUT_DIR",
            str(Path(__file__).resolve().parents[1] / 'experiments/artifacts/codex_v8_browser_staging'),
        ))
        output_dir.mkdir(parents=True, exist_ok=True)
        script = DOCS / "v8_browser_flow.cjs"
        self.assertTrue(script.exists(), f"missing browser flow script: {script}")
        command = [
            shutil.which("node") or "node",
            str(script),
            self.live_server_url,
            self.user.username,
            TEST_PASSWORD,
            str(output_dir),
            "CS-REAL-26,CS-REAL-32",
            "CS-START-PRESET-01",
            "艺术",
            "2026-10-31",
            "CS-REAL-26",
        ]
        from maps.config import AmapConfig
        map_config = AmapConfig(map_enabled=True, js_api_key="synthetic-browser-key",
                                js_security_code="synthetic-browser-security", load_state="ok")
        with patch("maps.config.load_config", return_value=map_config):
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + (result.stderr or ""))
        summary = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(summary["date"], "2026-10-31")
        trip = Trip.objects.filter(owner=self.user).latest("pk")
        run = SearchRun.objects.filter(trip=trip).latest("pk")
        adopted = trip.adopted_plan
        self.assertEqual(trip.status, "in_progress")
        manual_previews = trip.previews.exclude(pk=run.preview_id)
        summary["manual_formally_passed"] = any(preview.result_snapshot["formally_passed"] for preview in manual_previews)
        summary["ga_succeeded"] = run.status == SearchStatus.SUCCEEDED
        summary["adopted"] = bool(adopted and adopted.result_snapshot["formally_passed"])
        summary["trip_pk_test_database_only"] = trip.pk
        summary["ga_stop_reason"] = run.stop_reason
        summary["ga_counts"] = run.counts
        summary["adopted_plan_id_test_database_only"] = adopted.pk if adopted else None
        summary_path = output_dir / "v8-browser-summary.json"
        summary["summary_file"] = str(summary_path)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(summary["manual_formally_passed"])
        self.assertTrue(summary["ga_succeeded"])
        self.assertTrue(summary["adopted"])
        self.assertTrue(summary["mapPayloadVerified"])
        self.assertTrue(summary["manualLoadingAvailable"])
        self.assertTrue(summary["mapCanvasHiddenBeforeLoad"])
        self.assertIn("WGS84", summary["mapCoordinateSystems"])
        self.assertGreater(summary["mapPointCount"], 0)
        self.assertTrue(summary["executionStarted"])
        self.assertGreaterEqual(len(summary["screenshots"]), 10)
        self.assertTrue(all(Path(path).is_file() for path in summary["screenshots"]))
        print("V8_EDGE_BROWSER " + json.dumps(summary, ensure_ascii=False, sort_keys=True))

