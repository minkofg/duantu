"""T2 首轮验收修正的回归：R1 资料维护、R8 表单闭环、R9 条件与资料差异确认。"""

from __future__ import annotations

from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase

from catalog.models import CatalogState, Place, PlaceVersion, Tag, TransportLeg
from planning.models import ConditionVersion, PlanKind, Trip
from planning.testutils import PASSWORD, T2TestCase, import_catalog, make_users, seed_candidates


class AdminMaintenanceTests(T2TestCase):
    """R1：后台维护必须真的推进资料依据，且只在真实变化时推进一次。"""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("root", password=PASSWORD)
        self.client.force_login(self.admin)

    def _payload(self, place: Place, **overrides) -> dict:
        payload = {
            "code": place.code,
            "name": place.name,
            "kind": place.kind,
            "summary": place.summary,
            "is_enabled": "on" if place.is_enabled else "",
            "is_synthetic": "on" if place.is_synthetic else "",
            # T5 第二部分新增的资料完备性字段（后台显式维护，不由代码猜）
            "dataset": str(place.dataset_id) if place.dataset_id else "",
            "verification_status": place.verification_status,
            "planning_allowed": "on" if place.planning_allowed else "",
            "latitude": "" if place.latitude is None else str(place.latitude),
            "longitude": "" if place.longitude is None else str(place.longitude),
            "coordinate_status": place.coordinate_status,
            "coordinate_source_name": place.coordinate_source_name,
            "coordinate_source_url": place.coordinate_source_url,
            "coordinate_source_date": (
                place.coordinate_source_date.isoformat() if place.coordinate_source_date else ""
            ),
            "tags": [str(tag.pk) for tag in place.tags.all()],
            "versions-TOTAL_FORMS": "0",
            "versions-INITIAL_FORMS": "0",
            "versions-MIN_NUM_FORMS": "0",
            "versions-MAX_NUM_FORMS": "1000",
        }
        payload.update(overrides)
        return payload

    def test_unchanged_admin_save_does_not_bump_revision(self):
        before = CatalogState.current()
        place = Place.objects.get(code="SYN-A")
        response = self.client.post(f"/admin/catalog/place/{place.pk}/change/", self._payload(place))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CatalogState.current(), before)

    def test_disabling_through_admin_bumps_revision_once(self):
        before = CatalogState.current()
        place = Place.objects.get(code="SYN-A")
        response = self.client.post(
            f"/admin/catalog/place/{place.pk}/change/", self._payload(place, is_enabled="")
        )
        self.assertEqual(response.status_code, 302)
        place.refresh_from_db()
        self.assertFalse(place.is_enabled)
        self.assertEqual(CatalogState.current(), before + 1)

    def test_tag_change_through_admin_bumps_revision(self):
        before = CatalogState.current()
        place = Place.objects.get(code="SYN-A")
        extra = Tag.objects.create(slug="新增标签", name="新增标签")
        payload = self._payload(place)
        payload["tags"] = [str(tag.pk) for tag in place.tags.all()] + [str(extra.pk)]
        response = self.client.post(f"/admin/catalog/place/{place.pk}/change/", payload)
        self.assertEqual(response.status_code, 302)
        self.assertIn(extra, place.tags.all())
        self.assertEqual(CatalogState.current(), before + 1)

    def test_disabled_place_blocks_adoption(self):
        self.client.force_login(self.alice)
        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        self.client.force_login(self.admin)
        place = Place.objects.get(code="SYN-A")
        response = self.client.post(
            f"/admin/catalog/place/{place.pk}/change/", self._payload(place, is_enabled="")
        )
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.alice)
        adopted = self.adopt(trip, preview.pk, "after-disable")
        self.assertNotEqual(adopted.status_code, 302)
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())

    def test_catalog_revision_is_read_only_in_admin(self):
        state, _ = CatalogState.objects.get_or_create(pk=1)
        before = state.revision
        self.client.post(
            f"/admin/catalog/catalogstate/{state.pk}/change/",
            {"revision": "9999", "updated_at_0": "", "updated_at_1": ""},
        )
        state.refresh_from_db()
        self.assertEqual(state.revision, before)

    def test_referenced_place_cannot_change_identity(self):
        self.client.force_login(self.alice)
        trip = self.ready_trip(order="SYN-A", rests=())
        self.client.force_login(self.admin)
        place = Place.objects.get(code="SYN-A")
        response = self.client.post(
            f"/admin/catalog/place/{place.pk}/change/", self._payload(place, code="SYN-A2")
        )
        self.assertEqual(response.status_code, 200)
        place.refresh_from_db()
        self.assertEqual(place.code, "SYN-A")
        self.assertTrue(trip.plans.exists())

    def test_unreferenced_version_can_be_deleted_through_admin(self):
        place = Place.objects.get(code="SYN-E")
        spare = PlaceVersion.objects.create(
            place=place,
            version_no=place.latest_version().version_no + 1,
            ticket_status="known",
            ticket_cents=1,
            duration_status=place.latest_version().duration_status,
            visit_duration_seconds=place.latest_version().visit_duration_seconds,
            window_status=place.latest_version().window_status,
            open_windows=place.latest_version().open_windows,
            source_name="误建",
        )
        response = self.client.post(
            f"/admin/catalog/placeversion/{spare.pk}/delete/", {"post": "yes"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PlaceVersion.objects.filter(pk=spare.pk).exists())

    def test_referenced_version_cannot_be_deleted_through_admin(self):
        self.client.force_login(self.alice)
        trip = self.ready_trip(order="SYN-A", rests=())
        self.client.force_login(self.admin)
        used = Place.objects.get(code="SYN-A").latest_version()
        response = self.client.post(
            f"/admin/catalog/placeversion/{used.pk}/delete/", {"post": "yes"}
        )
        self.assertEqual(response.status_code, 302)  # 拒绝以消息形式给出，不删数据
        self.assertTrue(PlaceVersion.objects.filter(pk=used.pk).exists())

    def test_import_is_idempotent_for_revision(self):
        before = CatalogState.current()
        import_catalog()
        self.assertEqual(CatalogState.current(), before)


class ConditionFormTests(T2TestCase):
    """R8/R9：休息按索引回填、只改预算也能提交、条件先看确认卡再确认。"""

    def _condition_post(self, trip: Trip, *, budget: str = "50.00", rests=(("12:00:00", "13:00:00"),)):
        starts = [item[0] for item in rests]
        ends = [item[1] for item in rests]
        return {
            "expected_revision": trip.revision,
            "origin_code": "SYN-O0",
            "depart": "09:45:00",
            "deadline": "18:00:00",
            "budget_yuan": budget,
            "interest_tags": ["历史", "自然"],
            "rest_start": starts,
            "rest_end": ends,
            "reservation_codes": [],
        }

    def test_second_rest_slot_is_not_prefilled_with_the_first(self):
        trip = self.create_trip()
        self.client.post(f"/planning/trips/{trip.pk}/conditions/", self._condition_post(trip))
        page = self.client.get(f"/planning/trips/{trip.pk}/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        # 页面里应恰好出现一次 12:00:00，而不是两个休息槽都被回填
        self.assertEqual(html.count('value="12:00:00"'), 1)

    def test_changing_only_budget_resubmits_without_overlap_error(self):
        trip = self.create_trip()
        first = self.client.post(f"/planning/trips/{trip.pk}/conditions/", self._condition_post(trip))
        self.assertEqual(first.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(len(trip.current_condition.rest_intervals), 1)

        # 模拟浏览器只改预算后原样提交：第二段休息槽为空
        second = self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            self._condition_post(trip, budget="60.00", rests=(("12:00:00", "13:00:00"),)),
        )
        self.assertEqual(second.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.budget_cents, 6000)
        self.assertEqual(len(trip.current_condition.rest_intervals), 1)

    def test_multiple_rests_and_removal_work(self):
        trip = self.create_trip()
        self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            self._condition_post(trip, rests=(("12:00:00", "13:00:00"), ("15:00:00", "15:30:00"))),
        )
        trip.refresh_from_db()
        self.assertEqual(len(trip.current_condition.rest_intervals), 2)

        self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            self._condition_post(trip, rests=(("12:00:00", "13:00:00"),)),
        )
        trip.refresh_from_db()
        self.assertEqual(len(trip.current_condition.rest_intervals), 1)

    def test_form_error_keeps_entered_values(self):
        trip = self.create_trip()
        response = self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            self._condition_post(trip, rests=(("12:00:00", "13:00:00"), ("12:30:00", "13:30:00"))),
        )
        self.assertEqual(response.status_code, 400)
        html = response.content.decode("utf-8")
        self.assertIn("固定休息区间不能重叠", html)
        self.assertIn('value="12:30:00"', html)

    def test_condition_review_shows_diff_before_confirm(self):
        trip = self.create_trip()
        self.client.post(f"/planning/trips/{trip.pk}/conditions/", self._condition_post(trip))
        trip.refresh_from_db()
        before_versions = trip.conditions.count()

        review = self.client.post(
            f"/planning/trips/{trip.pk}/conditions/review/",
            self._condition_post(trip, budget="70.00"),
        )
        self.assertEqual(review.status_code, 200)
        html = review.content.decode("utf-8")
        self.assertIn("条件确认卡", html)
        self.assertIn("单人门票预算（分）", html)
        trip.refresh_from_db()
        self.assertEqual(trip.conditions.count(), before_versions)  # 确认前不写新版本

        confirm = self.client.post(
            f"/planning/trips/{trip.pk}/conditions/", self._condition_post(trip, budget="70.00")
        )
        self.assertEqual(confirm.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.conditions.count(), before_versions + 1)
        self.assertEqual(trip.current_condition.budget_cents, 7000)

    def test_condition_date_snapshot_does_not_follow_trip(self):
        trip = self.create_trip()
        self.client.post(f"/planning/trips/{trip.pk}/conditions/", self._condition_post(trip))
        trip.refresh_from_db()
        condition = trip.current_condition
        self.assertEqual(str(condition.trip_date), "2026-10-24")

        trip.refresh_from_db()
        self.client.post(
            f"/planning/trips/{trip.pk}/basics/",
            {"expected_revision": trip.revision, "name": "改名", "trip_date": "2026-10-25"},
        )
        trip.refresh_from_db()
        self.assertEqual(str(trip.trip_date), "2026-10-25")
        condition.refresh_from_db()
        self.assertEqual(str(condition.trip_date), "2026-10-24")

    def test_draft_name_and_date_edit_requires_expected_revision(self):
        trip = self.create_trip()
        stale = trip.revision
        self.client.post(
            f"/planning/trips/{trip.pk}/basics/",
            {"expected_revision": stale, "name": "第一次", "trip_date": "2026-10-24"},
        )
        response = self.client.post(
            f"/planning/trips/{trip.pk}/basics/",
            {"expected_revision": stale, "name": "第二次", "trip_date": "2026-10-24"},
        )
        self.assertEqual(response.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.name, "第一次")

    def test_catalog_diff_page_lists_field_level_changes(self):
        trip = self.ready_trip(order="SYN-A", budget="50.00", rests=())
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk)

        place = Place.objects.get(code="SYN-A")
        latest = place.latest_version()
        PlaceVersion.objects.create(
            place=place,
            version_no=latest.version_no + 1,
            ticket_status=latest.ticket_status,
            ticket_cents=4000,
            duration_status=latest.duration_status,
            visit_duration_seconds=latest.visit_duration_seconds,
            window_status=latest.window_status,
            open_windows=latest.open_windows,
            requires_reservation=latest.requires_reservation,
            rest_allowed=latest.rest_allowed,
            source_name="管理员更新（合成演示）",
        )

        page = self.client.get(f"/planning/trips/{trip.pk}/catalog-diff/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("标准票价（分）", html)
        self.assertIn("3000", html)
        self.assertIn("4000", html)


class CatalogMaintenanceUnitTests(TestCase):
    """R1：模型层的真实变化才推进 revision。"""

    @classmethod
    def setUpTestData(cls):
        import_catalog()
        cls.alice, cls.bob = make_users()
        seed_candidates(cls.alice)

    def test_unchanged_place_save_does_not_bump(self):
        place = Place.objects.get(code="SYN-A")
        before = CatalogState.current()
        place.save()
        self.assertEqual(CatalogState.current(), before)

    def test_transport_leg_creation_bumps(self):
        source = Place.objects.get(code="SYN-A")
        target = Place.objects.get(code="SYN-B")
        before = CatalogState.current()
        TransportLeg.objects.create(from_place=source, to_place=target, version_no=99, seconds=1)
        self.assertEqual(CatalogState.current(), before + 1)

    def test_version_is_immutable(self):
        version = Place.objects.get(code="SYN-A").latest_version()
        version.ticket_cents = 1
        with self.assertRaises(Exception):
            version.save()
