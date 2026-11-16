"""Admin maintenance -> stale preview -> regenerate/adopt -> stats -> moderation.

Uses imported real route data in an isolated test DB; no paid model calls.
"""
from django.test import TestCase
from django.urls import reverse
from django.forms.models import model_to_dict

from catalog.admin import PlaceVersionInline
from catalog.models import CatalogState, Place
from sharing.models import PublicRoute, PublicStatus, ReviewLog
from .models import GenerationRequest
from .test_realdata_business_v8 import V8ImportedCatalogMixin


class ManagementWorkflowTests(V8ImportedCatalogMixin, TestCase):
    def test_maintenance_regeneration_statistics_and_review_journey(self):
        code = "CS-REAL-32"
        self._add_candidates([code], must=[code])
        trip = self._trip("管理端完整流程", "2026-11-14")
        self._confirm(trip, [code], interest="自然", reservation_codes=[])
        first = self._ga(trip, "management-before-maintenance")
        original_preview = first.preview
        self.assertTrue(original_preview.result_snapshot["formally_passed"])

        self.client.force_login(self.admin_user)
        place = Place.objects.get(code=code)
        old = place.latest_version()
        before = CatalogState.current()
        payload = model_to_dict(place)
        payload["tags"] = list(place.tags.values_list("pk", flat=True))
        versions = list(place.versions.order_by("version_no"))
        payload.update({"versions-TOTAL_FORMS": len(versions) + 1, "versions-INITIAL_FORMS": len(versions),
                        "versions-MIN_NUM_FORMS": 0, "versions-MAX_NUM_FORMS": 1000, "_save": "保存"})
        for i, version in enumerate(versions):
            payload[f"versions-{i}-id"] = version.pk
            payload[f"versions-{i}-place"] = place.pk
        fields = model_to_dict(old, fields=PlaceVersionInline.fields)
        fields.update(version_no=old.version_no + 1, ticket_status="known", ticket_cents=500,
                      duration_status="known", visit_duration_seconds=5400, duration_source_kind="engineering_parameter",
                      window_status="known", open_windows="[[23400, 79200]]", closure_rules="{}",
                      requires_reservation_status="known", rest_allowed_status="known")
        prefix = f"versions-{len(versions)}-"
        for key, value in fields.items():
            if value is not None:
                payload[prefix + key] = value
        # Empty foreign-key/date inputs must be submitted as blanks, not None.
        payload = {key: "" if value is None else value for key, value in payload.items()}
        edited = self.client.post(reverse("admin:catalog_place_change", args=[place.pk]), payload)
        self.assertEqual(edited.status_code, 302, edited.context["adminform"].form.errors if edited.context else "")
        self.assertEqual(CatalogState.current(), before + 1)
        self.assertEqual(place.latest_version().ticket_cents, 500)
        old.refresh_from_db()
        self.assertEqual(old.ticket_cents, 0)

        self.client.force_login(self.user)
        trip.refresh_from_db()
        refused = self.client.post(reverse("planning:adopt", args=[trip.pk]), {
            "preview_id": original_preview.pk, "expected_revision": trip.revision, "request_key": "management-stale-adopt"})
        self.assertEqual(refused.status_code, 409)
        self.assertContains(refused, "CATALOG_UPDATED", status_code=409)
        self._confirm(trip, [code], interest="自然", reservation_codes=[])
        latest_run = self._ga(trip, "management-after-maintenance")
        plan = self._adopt(trip, latest_run, "management-new-adopt")
        self.assertEqual(plan.result_snapshot["cumulative_ticket_cents"], 500)
        self.assertEqual(plan.used_versions[code], place.latest_version().pk)

        published = self.client.post(reverse("sharing:publish", args=[trip.pk]), {
            "expected_revision": trip.revision, "request_key": "management-workflow-publish",
            "title": "管理流程测试路线", "confirmed_field": ["fields", "review"],
        })
        self.assertEqual(published.status_code, 302)
        route = PublicRoute.objects.get(source_trip=trip)
        public_projection = route.latest_version.projection
        self.client.force_login(self.admin_user)
        stats = self.client.get(reverse("planning:stats_dashboard"))
        self.assertEqual(stats.status_code, 200)
        self.assertGreaterEqual(stats.context["summary"]["passed"], 2)
        request_record = GenerationRequest.objects.filter(trip=trip).latest("pk")
        self.assertEqual(self.client.get(reverse("planning:request_summary", args=[request_record.pk])).status_code, 200)
        reviewed = self.client.post(reverse("admin:sharing_publicroute_changelist"), {
            "action": "takedown_selected", "_selected_action": [str(route.pk)], "index": 0,
            "reason": "管理完整流程：演示内容下架",
        })
        self.assertEqual(reviewed.status_code, 302)
        route.refresh_from_db()
        self.assertEqual(route.status, PublicStatus.HIDDEN)
        self.assertEqual(route.latest_version.projection, public_projection)
        log = ReviewLog.objects.get(target_id=route.pk, actor=self.admin_user)
        self.assertEqual(log.reason, "管理完整流程：演示内容下架")
        self.assertEqual(self.client.get(reverse("admin:sharing_reviewlog_changelist")).status_code, 200)
