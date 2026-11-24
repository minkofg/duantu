"""行程采用与执行状态回归测试：S1 采用复核、S2 资料与 revision 原子性、S3 单一活动、S4 缺省历史、S5 当前有效性。"""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TransactionTestCase
from django.urls import reverse

from catalog.models import CatalogState, Place, PlaceVersion, Tag
from planning import calc_adapter, services as planning_services
from planning.models import IdempotencyRecord, PlanKind
from planning.testutils import PASSWORD, T2TestCase

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"


class AdoptionRecheckTests(T2TestCase):
    """S1：采用必须用当前统一核算入口完整复核，不能只信旧布尔。"""

    def test_adoption_uses_current_unified_calculation(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        original = calc_adapter.calculate

        def failing(request):
            return replace(original(request), formally_passed=False, future_hard_constraints_passed=False)

        with patch.object(calc_adapter, "calculate", side_effect=failing):
            response = self.adopt(trip, preview.pk, "tail-final-validator")

        self.assertNotEqual(response.status_code, 302)
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())
        self.assertFalse(
            IdempotencyRecord.objects.filter(owner=self.alice, key="tail-final-validator").exists()
        )

    def test_successful_replay_returns_original_success_without_recalculation(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        first = self.adopt(trip, preview.pk, "replay-key")
        self.assertEqual(first.status_code, 302)
        trip.refresh_from_db()
        plans_before = trip.plans.count()

        # 采用后旧预览会失效；同 key 重放必须直接返回原成功，而不是重新核算后报错
        repeat = self.adopt(trip, preview.pk, "replay-key")
        self.assertEqual(repeat.status_code, 302)
        self.assertEqual(trip.plans.count(), plans_before)

    def test_same_key_with_different_payload_is_refused(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        self.assertEqual(self.adopt(trip, preview.pk, "fixed-key").status_code, 302)

        trip.refresh_from_db()
        self.save_draft(trip, "SYN-A")
        trip.refresh_from_db()
        self.create_preview(trip, "SYN-A")
        other = self.latest_preview(trip)
        response = self.adopt(trip, other.pk, "fixed-key")
        self.assertEqual(response.status_code, 409)

    def test_adopted_plan_stores_the_rechecked_conclusion(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        preview = self.latest_preview(trip)
        self.adopt(trip, preview.pk, "store-recheck")
        trip.refresh_from_db()
        plan = trip.adopted_plan
        self.assertEqual(plan.catalog_revision, CatalogState.current())
        self.assertTrue(plan.result_snapshot["formally_passed"])
        self.assertEqual(plan.used_versions["SYN-A"], Place.objects.get(code="SYN-A").latest_version().pk)


class CatalogAtomicityTests(T2TestCase):
    """S2：资料变更与 revision 同一提交，删除标签同样计入，结构不合法被拒绝。"""

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("tail-admin", password=PASSWORD)

    def test_admin_tag_deletion_bumps_revision(self):
        self.client.force_login(self.admin)
        tag = Tag.objects.create(slug="tail-unused", name="尾项测试标签")
        before = CatalogState.current()
        response = self.client.post(reverse("admin:catalog_tag_delete", args=[tag.pk]), {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Tag.objects.filter(pk=tag.pk).exists())
        self.assertGreater(CatalogState.current(), before)

    def test_admin_bulk_tag_deletion_bumps_once(self):
        self.client.force_login(self.admin)
        first = Tag.objects.create(slug="tail-bulk-1", name="批量一")
        second = Tag.objects.create(slug="tail-bulk-2", name="批量二")
        before = CatalogState.current()
        self.client.post(
            reverse("admin:catalog_tag_changelist"),
            {"action": "delete_selected", "_selected_action": [str(first.pk), str(second.pk)], "post": "yes"},
        )
        self.assertFalse(Tag.objects.filter(pk__in=[first.pk, second.pk]).exists())
        self.assertEqual(CatalogState.current(), before + 1, "批量删除只应推进一次 revision")

    def test_admin_rejects_invalid_open_windows(self):
        self.client.force_login(self.admin)
        old = Place.objects.get(code="SYN-A").latest_version()
        response = self.client.post(
            reverse("admin:catalog_placeversion_add"),
            {
                "place": str(old.place_id),
                "version_no": str(old.version_no + 1),
                "ticket_status": old.ticket_status,
                "ticket_cents": str(old.ticket_cents or ""),
                "duration_status": old.duration_status,
                "visit_duration_seconds": str(old.visit_duration_seconds or ""),
                "window_status": old.window_status,
                "open_windows": '[[1,"bad"]]',
                "rest_allowed": "on" if old.rest_allowed else "",
                "source_name": "非法资料",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("open_windows", response.context["adminform"].form.errors)
        self.assertFalse(
            PlaceVersion.objects.filter(place=old.place, version_no=old.version_no + 1).exists()
        )

    def test_admin_rejects_known_ticket_without_value(self):
        self.client.force_login(self.admin)
        old = Place.objects.get(code="SYN-A").latest_version()
        response = self.client.post(
            reverse("admin:catalog_placeversion_add"),
            {
                "place": str(old.place_id),
                "version_no": str(old.version_no + 1),
                "ticket_status": "known",
                "ticket_cents": "",
                "duration_status": old.duration_status,
                "visit_duration_seconds": str(old.visit_duration_seconds or ""),
                "window_status": old.window_status,
                "open_windows": json.dumps(old.open_windows),
                "source_name": "非法资料",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("ticket_cents", response.context["adminform"].form.errors)

    def test_adapter_reports_invalid_catalog_instead_of_crashing(self):
        place = Place.objects.get(code="SYN-A")
        latest = place.latest_version()
        bad = PlaceVersion.objects.create(
            place=place,
            version_no=latest.version_no + 1,
            ticket_status=latest.ticket_status,
            ticket_cents=latest.ticket_cents,
            duration_status=latest.duration_status,
            visit_duration_seconds=latest.visit_duration_seconds,
            window_status=latest.window_status,
            open_windows=[[1, "bad"]],
            source_name="绕过表单写入的非法资料",
        )
        trip = self.create_trip()
        self.confirm(trip, budget="50.00", rests=())
        response = self.save_draft(trip, "SYN-A")
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        preview_response = self.create_preview(trip, "SYN-A")
        self.assertEqual(preview_response.status_code, 302)
        trip.refresh_from_db()
        snapshot = self.latest_preview(trip).result_snapshot
        codes = [conflict["code"] for conflict in snapshot["conflicts"]]
        self.assertIn("CATALOG_DATA_INVALID", codes)
        self.assertFalse(snapshot["formally_passed"])
        self.assertTrue(any(str(bad.version_no) in c["message"] for c in snapshot["conflicts"] if c["code"] == "CATALOG_DATA_INVALID"))


class ActivityCorrectionTests(T2TestCase):
    """S3/S4：只允许一个进行中游览；缺省历史时刻保持缺省。"""

    def started(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(trip.status, "in_progress")
        return trip

    def test_correction_cannot_open_a_second_current_visit(self):
        trip = self.started()
        self.report(
            trip, "tail-b-done", current="10:30", current_location_code="SYN-B", place_code="SYN-B",
            arrive="10:00", visit_start="10:00", leave="10:30", result="completed",
        )
        self.report(
            trip, "tail-a-active", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:45", visit_start="10:45", estimated_leave="12:45",
        )
        visit = trip.visits.get(place__code="SYN-B")
        self.assertEqual(
            self.correct(
                trip, "tail-clear-b-result", target="visit", target_id=visit.pk, field="result",
                new_value="", reason="撤销误填结果",
            ).status_code,
            302,
        )
        response = self.correct(
            trip, "tail-reopen-b", target="visit", target_id=visit.pk, field="leave_sod",
            new_value="", reason="撤销误填离开",
        )
        trip.refresh_from_db()
        self.assertNotEqual(response.status_code, 302)
        self.assertEqual(trip.current_activity_place.code, "SYN-A")
        visit.refresh_from_db()
        self.assertIsNotNone(visit.leave_sod, "被拒绝的纠错不能留下半份修改")

    def test_report_cannot_open_a_second_current_visit(self):
        trip = self.started()
        self.report(
            trip, "first-active", current="10:30", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00",
        )
        response = self.report(
            trip, "second-active", current="11:00", current_location_code="SYN-B", place_code="SYN-B",
            arrive="10:45", visit_start="10:45",
        )
        self.assertEqual(response.status_code, 400)
        trip.refresh_from_db()
        self.assertEqual(trip.current_activity_place.code, "SYN-A")

    def test_activity_identity_change_does_not_inherit_forecast(self):
        trip = self.started()
        self.report(
            trip, "a-active", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:45", visit_start="10:45", estimated_leave="12:45",
        )
        trip.refresh_from_db()
        self.assertEqual(trip.estimated_leave_sod, 45900)

        # 关掉 A 的活动（清结果与离开前先确认已完成），再用纠错重新开启 A 的游览
        visit = trip.visits.get(place__code="SYN-A")
        self.assertEqual(
            self.correct(
                trip, "a-leave", target="visit", target_id=visit.pk, field="leave_sod",
                new_value="11:00", reason="实际已经离开",
            ).status_code,
            302,
        )
        trip.refresh_from_db()
        self.assertIsNone(trip.current_activity_place_id)
        self.assertIsNone(trip.estimated_leave_sod)

        response = self.correct(
            trip, "a-reopen", target="visit", target_id=visit.pk, field="leave_sod",
            new_value="", reason="离开时刻填错了",
        )
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.current_activity_place.code, "SYN-A")
        self.assertIsNone(trip.estimated_leave_sod, "活动重新开启后不能沿用旧预测")

    def test_partial_historical_result_can_be_corrected(self):
        trip = self.started()
        response = self.report(
            trip, "tail-partial-done", current="12:00", current_location_code="SYN-A",
            place_code="SYN-A", result="completed",
        )
        self.assertEqual(response.status_code, 302)
        visit = trip.visits.get(place__code="SYN-A")
        self.assertIsNone(visit.visit_start_sod)
        self.assertIsNone(visit.leave_sod)

        response = self.correct(
            trip, "tail-partial-correct", target="visit", target_id=visit.pk,
            field="result", new_value="left_early", reason="纠正实际游览结果",
        )
        self.assertEqual(response.status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.result, "left_early")
        self.assertIsNone(visit.visit_start_sod)
        self.assertIsNone(visit.leave_sod)

    def test_known_departure_without_start_can_be_corrected(self):
        """历史已知离开、开始未知：可以保存，也可以把离开改成另一个值。"""

        trip = self.started()
        response = self.report(
            trip, "known-leave", current="13:00", current_location_code="SYN-A",
            place_code="SYN-A", leave="12:00", result="completed",
        )
        self.assertEqual(response.status_code, 302)
        visit = trip.visits.get(place__code="SYN-A")
        self.assertIsNone(visit.visit_start_sod)

        response = self.correct(
            trip, "known-leave-correct", target="visit", target_id=visit.pk,
            field="leave_sod", new_value="12:10", reason="纠正离开时刻，开始仍未知",
        )
        self.assertEqual(response.status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.leave_sod, 43800)
        self.assertIsNone(visit.visit_start_sod)
        correction = trip.corrections.order_by("-id").first()
        self.assertEqual((correction.old_value, correction.new_value), ("43200", "43800"))

    def test_known_times_must_still_be_ordered_and_not_in_the_future(self):
        trip = self.started()
        self.report(
            trip, "ordered", current="13:00", current_location_code="SYN-A",
            place_code="SYN-A", arrive="12:00", leave="12:30", result="completed",
        )
        visit = trip.visits.get(place__code="SYN-A")

        too_early = self.correct(
            trip, "leave-before-arrive", target="visit", target_id=visit.pk,
            field="leave_sod", new_value="11:00", reason="离开早于到达",
        )
        self.assertEqual(too_early.status_code, 400)

        future = self.correct(
            trip, "leave-in-future", target="visit", target_id=visit.pk,
            field="leave_sod", new_value="14:00", reason="晚于当前时刻",
        )
        self.assertEqual(future.status_code, 400)
        visit.refresh_from_db()
        self.assertEqual(visit.leave_sod, 45000)

    def test_rest_correction_offers_chinese_labels(self):
        trip = self.started()
        self.report(
            trip, "rest-done", current="13:30", rest_start="12:00", rest_end="13:00",
            rest_kind="done", rest_note="按计划休息",
        )
        page = self.client.get(reverse("execution:detail", args=[trip.pk]))
        html = page.content.decode("utf-8")
        self.assertNotIn("done/missed", html)
        self.assertIn("已完成休息", html)
        self.assertIn("已错过休息", html)

        fact = trip.rest_facts.get()
        response = self.correct(
            trip, "rest-kind", target="rest", target_id=fact.pk, field="kind",
            new_value="missed", reason="其实没休息成",
        )
        self.assertEqual(response.status_code, 302)
        fact.refresh_from_db()
        self.assertEqual(fact.kind, "missed")


class CurrentPlanValidityTests(T2TestCase):
    """S5：页面当前有效性必须包含执行与预算。"""

    def test_overbudget_is_not_shown_as_current_valid_plan(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "overpay", current="12:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="11:00", result="completed", payment_yuan="120.00",
        )
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "仍是当前有效计划")
        self.assertContains(page, "执行已更新")

    def test_execution_update_is_flagged_even_before_budget_breaks(self):
        trip = self.adopted_started_trip(rests=())
        self.report(trip, "start-a", current="10:30", current_location_code="SYN-A",
                    place_code="SYN-A", arrive="10:00", visit_start="10:00")
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertNotContains(page, "仍是当前有效计划")

    def test_in_progress_catalog_check_uses_frozen_basis(self):
        trip = self.adopted_started_trip(order="SYN-A", rests=())
        latest = Place.objects.get(code="SYN-A").latest_version()
        PlaceVersion.objects.create(
            place=latest.place,
            version_no=latest.version_no + 1,
            ticket_status=latest.ticket_status,
            ticket_cents=4000,
            duration_status=latest.duration_status,
            visit_duration_seconds=latest.visit_duration_seconds,
            window_status=latest.window_status,
            open_windows=latest.open_windows,
            source_name="执行中后台更新",
        )
        trip.refresh_from_db()
        status = planning_services.current_plan_status(trip)
        self.assertFalse(status["catalog_stale"], "执行中应按冻结依据判断，不因全局修订号变化而判定必须换新价")
        self.assertEqual(trip.frozen_versions["SYN-A"], latest.pk)


class ImportAtomicityTests(TransactionTestCase):
    """S2：导入失败必须连同 revision 一起回滚；成功时 bump 发生在事务内。"""

    def setUp(self):
        call_command("import_synthetic_catalog", verbosity=0)

    def _input_file(self, mutate):
        raw = json.loads(SAMPLE.read_text(encoding="utf8"))
        mutate(raw)
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "tail-input.json"
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf8")
        return path

    def test_import_bumps_inside_the_same_transaction(self):
        path = self._input_file(lambda raw: raw["nodes"][0].update(name="原子性探针起点"))
        original = CatalogState.bump
        observed: list[bool] = []

        def observe():
            observed.append(connection.in_atomic_block)
            return original()

        with patch.object(CatalogState, "bump", side_effect=observe):
            call_command("import_synthetic_catalog", path=str(path), verbosity=0)
        self.assertTrue(observed)
        self.assertTrue(all(observed), "资料与 revision 必须同一提交")

    def test_failed_import_rolls_back_revision_and_data(self):
        def invalid(raw):
            raw["nodes"][0]["name"] = "应被回滚的起点"
            del raw["nodes"][1]["name"]

        path = self._input_file(invalid)
        before_revision = CatalogState.current()
        before_name = Place.objects.get(code="SYN-O0").name
        with self.assertRaises((KeyError, ValueError)):
            call_command("import_synthetic_catalog", path=str(path), verbosity=0)
        self.assertEqual(Place.objects.get(code="SYN-O0").name, before_name)
        self.assertEqual(CatalogState.current(), before_revision, "失败导入不能推进 revision")
