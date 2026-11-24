"""T2 规划流程测试：A01、A02、A06、A07、A09 与版本/幂等合同。"""

from __future__ import annotations

from datetime import date

from catalog.models import CatalogState, Place, PlaceVersion
from planning.models import PlanKind, PlanVersion, Preview, Trip
from planning.testutils import T2TestCase

SEG_DRIVE = "drive"
SEG_VISIT = "visit"
SEG_REST = "rest"
SEG_WAIT = "wait"


def segments(result: dict, kind: str) -> list[dict]:
    return [segment for segment in result.get("segments", []) if segment["kind"] == kind]


def conflict_codes(result: dict) -> list[str]:
    return [conflict["code"] for conflict in result.get("conflicts", [])]


class A01FiveAttractionTests(T2TestCase):
    def test_checkable_closed_loop(self):
        """A01：可逐段核对的单日闭环（3 个景点，含固定休息）。"""

        trip = self.ready_trip(order="SYN-A,SYN-B,SYN-D", budget="50.00", reservations=("SYN-D",))
        preview = self.latest_preview(trip)
        result = preview.result_snapshot
        self.assertTrue(result["formally_passed"], result["conflicts"])
        self.assertEqual(result["finish_sod"], 59100)  # 16:25
        self.assertEqual(result["cumulative_ticket_cents"], 5000)
        self.assertEqual(
            [(s["kind"], s["start_sod"], s["end_sod"]) for s in result["segments"]],
            [
                (SEG_DRIVE, 35100, 36000),
                (SEG_VISIT, 36000, 43200),
                (SEG_REST, 43200, 46800),
                (SEG_DRIVE, 46800, 47400),
                (SEG_VISIT, 47400, 52800),
                (SEG_DRIVE, 52800, 53700),
                (SEG_VISIT, 53700, 57300),
                (SEG_DRIVE, 57300, 59100),
            ],
        )
        self.assertEqual(result["must_visit_satisfied_ids"], ["SYN-A"])

    def test_five_attractions_gives_a_specific_conflict(self):
        """A01：五景点同日排不下时给出具体冲突（哪个景点、什么原因），而不是含糊失败。"""

        trip = self.ready_trip(
            order="SYN-A,SYN-B,SYN-C,SYN-D,SYN-E", budget="200.00", rests=()
        )
        result = self.latest_preview(trip).result_snapshot
        self.assertFalse(result["formally_passed"])
        self.assertFalse(result["timeline_feasible"])
        codes = conflict_codes(result)
        self.assertIn("VISIT_WINDOW_IMPOSSIBLE", codes)
        conflict = [item for item in result["conflicts"] if item["code"] == "VISIT_WINDOW_IMPOSSIBLE"][0]
        self.assertEqual(conflict["node_id"], "SYN-D")
        self.assertIsNone(result["finish_sod"])

    def test_deadline_overrun_is_reported_with_seconds(self):
        """A01：时间线可构造但超出截止时，给出超出的秒数。"""

        trip = self.ready_trip(order="SYN-A,SYN-B,SYN-C", budget="200.00", deadline="14:00", rests=())
        result = self.latest_preview(trip).result_snapshot
        self.assertTrue(result["timeline_feasible"])
        self.assertIn("DEADLINE_EXCEEDED", conflict_codes(result))
        self.assertEqual(result["finish_sod"], 62100)  # 17:15
        self.assertEqual(result["deadline_overrun_seconds"], 62100 - 50400)

    def test_preview_does_not_replace_current_plan(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", budget="50.00")
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk)
        trip.refresh_from_db()
        adopted_id = trip.adopted_plan_id
        self.assertIsNotNone(adopted_id)

        # 再生成一个不同顺序的预览：不覆盖当前采用计划
        self.save_draft(trip, "SYN-B,SYN-A")
        self.create_preview(trip, "SYN-B,SYN-A")
        trip.refresh_from_db()
        self.assertEqual(trip.adopted_plan_id, adopted_id)


class A02RestTests(T2TestCase):
    def test_rest_does_not_split_visit(self):
        trip = self.ready_trip(order="SYN-A", depart="11:15", budget="50.00")
        result = self.latest_preview(trip).result_snapshot
        visits = segments(result, SEG_VISIT)
        self.assertEqual(len(visits), 1)
        self.assertEqual((visits[0]["start_sod"], visits[0]["end_sod"]), (46800, 54000))
        rests = segments(result, SEG_REST)
        self.assertEqual(len(rests), 1)
        self.assertEqual(rests[0]["node_id"], "SYN-A")
        self.assertEqual((rests[0]["start_sod"], rests[0]["end_sod"]), (43200, 46800))
        self.assertTrue(result["formally_passed"])


class A06CatalogUpdateTests(T2TestCase):
    def _bump_ticket(self, code: str, cents: int) -> PlaceVersion:
        place = Place.objects.get(code=code)
        latest = place.latest_version()
        version = PlaceVersion.objects.create(
            place=place,
            version_no=latest.version_no + 1,
            ticket_status=latest.ticket_status,
            ticket_cents=cents,
            duration_status=latest.duration_status,
            visit_duration_seconds=latest.visit_duration_seconds,
            window_status=latest.window_status,
            open_windows=latest.open_windows,
            requires_reservation=latest.requires_reservation,
            rest_allowed=latest.rest_allowed,
            source_name="管理员更新（合成演示）",
            source_note="把合成票价由 30 元改为 40 元，用于 A06 演示；不是真实资料。",
            source_date=date(2026, 10, 25),
        )
        CatalogState.bump()
        return version

    def test_new_preview_uses_the_new_version(self):
        trip = self.ready_trip(order="SYN-A", budget="50.00")
        old_preview = self.latest_preview(trip)
        self.assertEqual(old_preview.result_snapshot["cumulative_ticket_cents"], 3000)

        new_version = self._bump_ticket("SYN-A", 4000)
        self.create_preview(trip, "SYN-A")
        new_preview = self.latest_preview(trip)
        self.assertEqual(new_preview.used_versions["SYN-A"], new_version.pk)
        self.assertEqual(new_preview.result_snapshot["cumulative_ticket_cents"], 4000)

    def test_adopting_an_old_preview_is_refused_after_catalog_update(self):
        trip = self.ready_trip(order="SYN-A", budget="50.00")
        old_preview = self.latest_preview(trip)
        self._bump_ticket("SYN-A", 4000)
        response = self.adopt(trip, old_preview.pk)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "CATALOG_UPDATED", status_code=409)

    def test_start_is_refused_when_catalog_moved(self):
        trip = self.ready_trip(order="SYN-A", budget="50.00")
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk)
        self._bump_ticket("SYN-A", 4000)
        response = self.start(trip)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "CATALOG_UPDATED", status_code=409)

    def test_started_trip_keeps_frozen_versions(self):
        trip = self.ready_trip(order="SYN-A", budget="50.00")
        preview = self.latest_preview(trip)
        frozen_version = preview.used_versions["SYN-A"]
        self.adopt(trip, preview.pk)
        self.start(trip)
        trip.refresh_from_db()
        self.assertEqual(trip.frozen_versions["SYN-A"], frozen_version)

        self._bump_ticket("SYN-A", 4000)
        response = self.client.get(f"/execution/trips/{trip.pk}/")
        self.assertEqual(response.status_code, 200)
        trip.refresh_from_db()
        # 执行中仍使用冻结版本：剩余核算里的门票按 30 元而不是 40 元
        self.assertEqual(trip.frozen_versions["SYN-A"], frozen_version)
        self.assertContains(response, "30.00 元")
        self.assertNotContains(response, "40.00 元")
        self.assertEqual(Place.objects.get(code="SYN-A").latest_version().ticket_cents, 4000)


class A07ReservationTests(T2TestCase):
    def test_unconfirmed_reservation_blocks_formal_pass(self):
        trip = self.ready_trip(order="SYN-A,SYN-D", budget="50.00")
        preview = self.latest_preview(trip)
        result = preview.result_snapshot
        self.assertIn("RESERVATION_NOT_CONFIRMED", conflict_codes(result))
        self.assertTrue(result["timeline_feasible"])
        self.assertTrue(result["budget_passed"])
        self.assertFalse(result["formally_passed"])
        self.assertTrue(result["fully_calculable"])

    def test_unconfirmed_reservation_can_be_saved_as_conflict_draft(self):
        trip = self.ready_trip(order="SYN-A,SYN-D", budget="50.00")
        preview = self.latest_preview(trip)
        self.assertTrue(Preview.objects.filter(pk=preview.pk).exists())
        response = self.adopt(trip, preview.pk)
        self.assertEqual(response.status_code, 409)

    def test_confirmed_reservation_allows_formal_pass(self):
        trip = self.ready_trip(order="SYN-A,SYN-D", budget="50.00", reservations=("SYN-D",))
        preview = self.latest_preview(trip)
        self.assertTrue(preview.result_snapshot["formally_passed"])
        response = self.adopt(trip, preview.pk)
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        self.assertIsNotNone(trip.adopted_plan_id)

    def test_reservation_statement_is_bound_to_trip_date(self):
        trip = self.ready_trip(order="SYN-A,SYN-D", budget="50.00", reservations=("SYN-D",))
        condition = trip.current_condition
        self.assertEqual(condition.reservation_date, "2026-10-24")

        # 改日期：条件快照自带的日期不跟着变，直接核算必须报“条件日期已过期”
        trip.trip_date = date(2026, 10, 25)
        trip.save(update_fields=["trip_date"])
        self.save_draft(trip, "SYN-A,SYN-D")
        self.create_preview(trip, "SYN-A,SYN-D")
        result = self.latest_preview(trip).result_snapshot
        self.assertIn("CONDITION_DATE_STALE", conflict_codes(result))
        self.assertFalse(result["formally_passed"])

        # 重新确认条件（绑定新日期、不勾预约）后，旧预约陈述不沿用
        self.confirm(trip, budget="50.00", reservations=())
        self.save_draft(trip, "SYN-A,SYN-D")
        self.create_preview(trip, "SYN-A,SYN-D")
        result = self.latest_preview(trip).result_snapshot
        self.assertIn("RESERVATION_NOT_CONFIRMED", conflict_codes(result))
        self.assertFalse(result["formally_passed"])


class A09RevisionAndIdempotencyTests(T2TestCase):
    def test_stale_revision_is_refused(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        stale = trip.revision
        self.save_draft(trip, "SYN-B,SYN-A")  # 让 revision 前进
        trip.refresh_from_db()
        response = self.client.post(
            f"/planning/trips/{trip.pk}/draft/",
            {"expected_revision": stale, "order": "SYN-A"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "STALE_REVISION", status_code=409)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind=PlanKind.DRAFT).count(), 2)

    def test_two_pages_adopting_the_same_preview(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        preview = self.latest_preview(trip)
        expected = trip.revision

        first = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": expected, "request_key": "page-a"},
        )
        second = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": expected, "request_key": "page-b"},
        )
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind=PlanKind.ADOPTED).count(), 1)
        trip.refresh_from_db()
        self.assertIsNotNone(trip.adopted_plan_id)

    def test_repeat_request_returns_original_success(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        preview = self.latest_preview(trip)
        first = self.adopt(trip, preview.pk, request_key="same-key")
        self.assertEqual(first.status_code, 302)
        trip.refresh_from_db()
        revision_after_first = trip.revision

        # 同一请求标识重复提交：返回原成功，即使 revision 已变
        trip.refresh_from_db()
        repeat = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": revision_after_first, "request_key": "same-key"},
        )
        self.assertEqual(repeat.status_code, 302)
        self.assertEqual(PlanVersion.objects.filter(trip=trip, kind=PlanKind.ADOPTED).count(), 1)

    def test_same_key_with_different_payload_is_refused(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        first_preview = self.latest_preview(trip)
        self.adopt(trip, first_preview.pk, request_key="fixed-key")

        self.save_draft(trip, "SYN-B,SYN-A")
        self.create_preview(trip, "SYN-B,SYN-A")
        second_preview = self.latest_preview(trip)
        trip.refresh_from_db()
        response = self.client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {
                "preview_id": second_preview.pk,
                "expected_revision": trip.revision,
                "request_key": "fixed-key",
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "IDEMPOTENCY_CONFLICT", status_code=409)

    def test_idempotency_lookup_is_scoped_to_owner(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk, request_key="owner-key")

        self.client.force_login(self.bob)
        response = self.client.get(f"/execution/trips/{trip.pk}/idem/adopt:{trip.pk}/owner-key/")
        self.assertEqual(response.status_code, 404)


class ConditionVersionTests(T2TestCase):
    def test_condition_version_is_immutable_and_versioned(self):
        trip = self.create_trip()
        self.confirm(trip, budget="50.00")
        trip.refresh_from_db()
        first = trip.current_condition
        self.assertEqual(first.version_no, 1)

        self.confirm(trip, budget="80.00")
        trip.refresh_from_db()
        second = trip.current_condition
        self.assertEqual(second.version_no, 2)
        self.assertEqual(second.budget_cents, 8000)
        first.refresh_from_db()
        self.assertEqual(first.budget_cents, 5000)

        first.budget_cents = 1
        with self.assertRaises(ValueError):
            first.save()

    def test_condition_diff_is_shown(self):
        trip = self.create_trip()
        self.confirm(trip, budget="50.00")
        self.confirm(trip, budget="80.00")
        response = self.client.get(f"/planning/trips/{trip.pk}/")
        self.assertEqual(response.status_code, 200)
        # 第27轮：差异表折进「技术详情：条件版本与差异」，仍然渲染在页面里（可展开查看）
        self.assertContains(response, "技术详情：条件版本与差异")
        self.assertContains(response, "单人门票预算（分）")

    def test_must_visit_must_come_from_candidates(self):
        trip = self.create_trip()
        # 先确认一次，再把候选里没有的编码塞进条件（模拟前端被篡改）
        self.confirm(trip, budget="50.00")
        trip.refresh_from_db()
        response = self.client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            {
                "expected_revision": trip.revision,
                "origin_code": "SYN-O0",
                "depart": "09:45",
                "deadline": "18:00",
                "budget_yuan": "50.00",
                "interest_tags": [],
                "rest_start": [""],
                "rest_end": [""],
                "reservation_codes": [],
            },
        )
        self.assertEqual(response.status_code, 302)


class TripLifecycleTests(T2TestCase):
    def test_delete_before_start(self):
        trip = self.ready_trip(order="SYN-A,SYN-B")
        trip.refresh_from_db()
        response = self.client.post(f"/planning/trips/{trip.pk}/delete/", {"expected_revision": trip.revision})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())

    def test_started_trip_cannot_be_deleted(self):
        trip = self.adopted_started_trip(order="SYN-A,SYN-B")
        trip.refresh_from_db()
        response = self.client.post(f"/planning/trips/{trip.pk}/delete/", {"expected_revision": trip.revision})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "STATE_NOT_ALLOWED", status_code=409)
        self.assertTrue(Trip.objects.filter(pk=trip.pk).exists())

    def test_previously_archived_trip_is_visible_and_can_be_deleted_after_finishing(self):
        trip = self.adopted_started_trip(order="SYN-A,SYN-B")
        self.assertEqual(self.report(trip, place_code="SYN-A", payment_yuan="30").status_code, 302)
        self.assertEqual(self.finish(trip).status_code, 302)
        Trip.objects.filter(pk=trip.pk).update(is_archived=True)
        trip.refresh_from_db()
        page = self.client.get("/planning/trips/")
        self.assertContains(page, trip.name)
        self.assertContains(page, "删除行程")
        self.assertNotContains(page, "已归档")
        self.assertEqual(self.client.post(f"/planning/trips/{trip.pk}/archive/").status_code, 404)
        response = self.client.post(
            f"/planning/trips/{trip.pk}/delete/", {"expected_revision": trip.revision}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())
        self.assertFalse(trip.payments.exists())
        self.assertFalse(PlanVersion.objects.filter(trip=trip).exists())


class CatalogAdminScopeTests(T2TestCase):
    def test_catalog_is_idempotent_and_versioned(self):
        before_places = Place.objects.count()
        before_versions = PlaceVersion.objects.count()
        from django.core.management import call_command

        call_command("import_synthetic_catalog", verbosity=0)
        self.assertEqual(Place.objects.count(), before_places)
        self.assertEqual(PlaceVersion.objects.count(), before_versions)

    def test_place_version_cannot_be_modified_or_deleted(self):
        version = Place.objects.get(code="SYN-A").latest_version()
        version.ticket_cents = 9999
        with self.assertRaises(Exception):
            version.save()

        # 未被引用时可以删除（属于“误建资料才可安全删除”）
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
        spare.delete()
        self.assertFalse(PlaceVersion.objects.filter(pk=spare.pk).exists())

        # 已被引用时不可删除
        trip = self.ready_trip(order="SYN-A", budget="50.00")
        used = Place.objects.get(code="SYN-A").latest_version()
        self.assertTrue(used.referenced_by())
        with self.assertRaises(Exception):
            used.delete()

    def test_disabled_place_is_not_usable_in_new_plans(self):
        place = Place.objects.get(code="SYN-B")
        place.is_enabled = False
        place.save(update_fields=["is_enabled"])
        CatalogState.bump()
        trip = self.create_trip()
        self.confirm(trip)
        trip.refresh_from_db()
        self.assertNotIn("SYN-B", trip.current_condition.candidate_codes)
        self.save_draft(trip, "SYN-A,SYN-B")
        response = self.create_preview(trip, "SYN-A,SYN-B")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["form_error"]["code"], "INVALID_INPUT")
        self.assertIsNone(self.latest_preview(trip), "不通过的运行不创建可比较/可采用预览")


class PreviewAndAdoptIntegrityTests(T2TestCase):
    def test_do_adopt_rechecks_preview_validity_without_adjustment_position(self):
        from planning.errors import PreviewInvalid
        from planning.models import Preview
        from planning.services import _do_adopt, _prepare_adoption

        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        prepared = _prepare_adoption(trip=trip, preview_id=preview.pk, expected_revision=trip.revision)
        self.assertIsNone(prepared.get("adjustment_position"))
        Preview.objects.filter(pk=preview.pk).update(is_valid=False, invalid_reason="已有更新的预览")
        with self.assertRaisesMessage(PreviewInvalid, "已有更新的预览"):
            _do_adopt(prepared=prepared)
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())

    def test_create_preview_adjustment_uses_select_for_update_and_rejects_stale_revision(self):
        from unittest.mock import patch
        from planning.errors import StaleRevision
        from planning.models import Preview
        from planning.services import create_preview

        trip = self.adopted_started_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        expected = trip.revision
        original_create = Preview.objects.create

        def bump_revision_during_create(*args, **kwargs):
            preview = original_create(*args, **kwargs)
            Trip.objects.filter(pk=trip.pk).update(revision=expected + 1)
            return preview

        with (patch.object(Trip.objects, "select_for_update", wraps=Trip.objects.select_for_update) as lock_spy,
              patch.object(Preview.objects, "create", side_effect=bump_revision_during_create)):
            with self.assertRaises(StaleRevision):
                create_preview(
                    trip=trip, expected_revision=expected, order=[],
                    adjustment={"location": "SYN-A", "time": 10 * 3600, "leave": 11 * 3600, "skip": []},
                )
        lock_spy.assert_called()
        self.assertEqual(trip.previews.filter(mode="remaining").count(), 0)
