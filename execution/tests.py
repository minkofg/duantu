"""执行流程测试：A03、A04、A05 与报告/纠错/结束合同。"""

from __future__ import annotations

from execution.models import Correction, TripDeviation, TripPayment, TripVisit
from planning.models import Preview
from planning.testutils import T2TestCase


class AdjustmentReceiptTests(T2TestCase):
    def test_preview_failure_reports_saved_facts_and_fresh_retry_on_both_pages(self):
        from unittest.mock import patch
        from django.urls import reverse
        from planning.errors import InvalidInput
        for source in ("execution", "assistant"):
            with self.subTest(source=source):
                trip = self.adopted_started_trip(order="SYN-A,SYN-B", budget="100.00", rests=())
                self.report(trip, request_key=f"visit-{trip.pk}", current="12:00", place_code="SYN-A",
                            arrive="09:45", visit_start="09:45", leave="11:45", result="completed", payment_yuan="20")
                trip.refresh_from_db()
                visits = list(trip.visits.values())
                payments = list(trip.payments.values())
                old_revision = trip.revision
                old_key = f"failed-{trip.pk}"
                def fail(**kwargs):
                    trip.refresh_from_db()
                    self.assertEqual(trip.reported_location.code, "SYN-O0")
                    self.assertEqual(trip.reported_current_sod, 12 * 3600 + 600)
                    raise InvalidInput("注入故障：后续路线无法核算")
                with patch("execution.adjustment.planning.create_preview", side_effect=fail):
                    page = self.client.post(reverse("execution:adjust", args=[trip.pk]), {
                        "request_key": old_key, "expected_revision": old_revision, "location_code": "SYN-O0",
                        "adjust_time": "12:10", "adjust_leave": "12:15", "return_to": source,
                    })
                self.assertEqual(page.status_code, 400)
                trip.refresh_from_db()
                self.assertGreater(trip.revision, old_revision)
                self.assertEqual(list(trip.visits.values()), visits)
                self.assertEqual(list(trip.payments.values()), payments)
                for text in ("已保存执行事实", "12:10", "12:15", "注入故障：后续路线无法核算",
                             f"最新进度版本：{trip.revision}", "按最新进度重试预览", trip.reported_location.name):
                    self.assertContains(page, text, status_code=400)
                self.assertTemplateUsed(page, "planning/assistant.html" if source == "assistant" else "execution/detail.html")
                self.assertContains(page, f'name="expected_revision" value="{trip.revision}"', status_code=400)
                context = page.context["adjustment"] if source == "assistant" else page.context
                self.assertNotEqual(context["request_key"] + "-adjust", old_key)
                retry = self.client.post(reverse("execution:adjust", args=[trip.pk]), {
                    "request_key": context["request_key"] + "-adjust", "expected_revision": trip.revision,
                    "location_code": "SYN-O0", "adjust_time": "12:10", "adjust_leave": "12:15",
                    "return_to": source,
                })
                self.assertEqual(retry.status_code, 302)


class A03OverBudgetTests(T2TestCase):
    def _prepare(self):
        # 必去 SYN-A 必须在顺序里；SYN-D 要求预约，因此一并确认
        trip = self.adopted_started_trip(
            order="SYN-A,SYN-C,SYN-D",
            budget="100.00",
            rests=(),
            reservations=("SYN-D",),
        )
        self.assertEqual(trip.status, "in_progress")
        self.report(trip, request_key="r-now", current="16:10", current_location_code="SYN-O0")
        self.report(trip, request_key="p-c", place_code="SYN-C", payment_yuan="45.00")
        self.report(trip, request_key="p-d", place_code="SYN-D", payment_yuan="25.00")
        self.report(trip, request_key="p-e", place_code="SYN-E", payment_yuan="50.00")
        for key, code, arrive, leave in (
            ("v-a", "SYN-A", "09:45", "11:45"),
            ("v-c", "SYN-C", "11:58", "14:58"),
            ("v-d", "SYN-D", "15:04", "16:04"),
        ):
            response = self.report(
                trip,
                request_key=key,
                current="16:10",
                place_code=code,
                arrive=arrive,
                visit_start=arrive,
                leave=leave,
                result="completed",
            )
            self.assertEqual(response.status_code, 302, code)
        return trip

    def test_actual_payment_over_budget_is_saved_and_history_kept(self):
        trip = self._prepare()
        self.assertEqual(TripPayment.objects.filter(trip=trip).count(), 3)
        total = sum(TripPayment.objects.filter(trip=trip).values_list("amount_cents", flat=True))
        self.assertEqual(total, 12000)

        deviation = TripDeviation.objects.filter(trip=trip, kind="overspend").first()
        self.assertIsNotNone(deviation)
        self.assertEqual(deviation.amount_cents, 2000)

        response = self.client.get(f"/execution/trips/{trip.pk}/?report=1")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "累计门票费用")
        self.assertContains(response, "BUDGET_EXCEEDED")
        self.assertContains(response, "仅返程预览不满足正式条件")

    def test_raising_budget_passes_new_condition_but_keeps_old_failure(self):
        trip = self._prepare()
        self.assertTrue(TripDeviation.objects.filter(trip=trip, kind="overspend", amount_cents=2000).exists())

        self.confirm(trip, budget="130.00", rests=())
        response = self.client.get(f"/execution/trips/{trip.pk}/?report=1")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "BUDGET_EXCEEDED")

        trip.refresh_from_db()
        self.assertEqual(trip.current_condition.budget_cents, 13000)
        # 旧条件下的超支偏差仍在
        self.assertTrue(TripDeviation.objects.filter(trip=trip, kind="overspend", amount_cents=2000).exists())

    def test_return_only_requires_confirmed_completion_and_budget(self):
        trip = self._prepare()
        trip.refresh_from_db()
        response = self.client.get(f"/execution/trips/{trip.pk}/?report=1")
        self.assertContains(response, "仅返程 / 仅返程可用")
        self.assertEqual(TripVisit.objects.filter(trip=trip, result="completed").count(), 3)


class A04PredictionTests(T2TestCase):
    def test_actual_leave_invalidates_prediction_preview(self):
        trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        self.report(
            trip,
            request_key="start-visit",
            current="11:30",
            place_code="SYN-A",
            arrive="11:00",
            visit_start="11:00",
            estimated_leave="15:00",
        )
        trip.refresh_from_db()
        self.assertEqual(trip.estimated_leave_sod, 15 * 3600)
        self.assertEqual(trip.current_activity_place.code, "SYN-A")

        self.save_draft(trip, "SYN-A")
        self.create_preview(trip, "")
        preview = trip.previews.order_by("-created_at").first()
        self.assertTrue(preview.is_valid)
        # 预测只作为固定段的预测，不写成实际完成
        self.assertEqual(TripVisit.objects.get(trip=trip, place__code="SYN-A").leave_sod, None)

        self.report(
            trip,
            request_key="actual-leave",
            current="15:30",
            place_code="SYN-A",
            leave="15:20",
            result="completed",
        )
        preview.refresh_from_db()
        self.assertFalse(preview.is_valid)
        self.assertIn("执行事实", preview.invalid_reason)

        trip.refresh_from_db()
        self.assertIsNone(trip.current_activity_place_id)
        self.assertEqual(TripVisit.objects.get(trip=trip, place__code="SYN-A").leave_sod, 15 * 3600 + 20 * 60)


class A05VisitResultTests(T2TestCase):
    def _report_result(self, result_value: str):
        trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        self.report(
            trip,
            request_key="v",
            current="12:30",
            place_code="SYN-A",
            arrive="11:00",
            visit_start="11:00",
            leave="12:00",
            result=result_value,
        )
        return trip

    def test_confirmed_completion_satisfies_must_visit_despite_short_stay(self):
        trip = self._report_result("completed")
        visit = TripVisit.objects.get(trip=trip, place__code="SYN-A")
        self.assertEqual(visit.leave_sod - visit.visit_start_sod, 3600)  # 实际 60 分钟
        response = self.client.get(f"/execution/trips/{trip.pk}/?report=1")
        self.assertNotContains(response, "MUST_VISIT_UNMET")

    def test_left_early_leaves_must_visit_unmet(self):
        trip = self._report_result("left_early")
        response = self.client.get(f"/execution/trips/{trip.pk}/?report=1")
        self.assertContains(response, "MUST_VISIT_UNMET")

    def test_same_times_different_results(self):
        completed = self._report_result("completed")
        left_early = self._report_result("left_early")
        for trip in (completed, left_early):
            visit = TripVisit.objects.get(trip=trip, place__code="SYN-A")
            self.assertEqual(visit.leave_sod - visit.visit_start_sod, 3600)
        self.assertEqual(TripVisit.objects.get(trip=completed, place__code="SYN-A").result, "completed")
        self.assertEqual(TripVisit.objects.get(trip=left_early, place__code="SYN-A").result, "left_early")


class ReportValidationTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.adopted_started_trip(order="SYN-A", budget="50.00")

    def test_actual_time_after_current_is_refused(self):
        response = self.report(self.trip, request_key="bad-1", current="15:00", place_code="SYN-A", arrive="16:00")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["form_error"]["code"], "INVALID_INPUT")
        self.assertContains(response, response.context["form_error"]["message"], status_code=400)
        self.assertFalse(TripVisit.objects.filter(trip=self.trip).exists())

    def test_origin_cannot_be_reported_as_a_visit(self):
        response = self.report(self.trip, request_key="bad-2", current="15:00", place_code="SYN-O0", arrive="10:00")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["form_error"]["code"], "INVALID_INPUT")
        self.assertContains(response, response.context["form_error"]["message"], status_code=400)

    def test_leave_ends_current_activity(self):
        self.report(
            self.trip,
            request_key="ok-1",
            current="11:30",
            place_code="SYN-A",
            visit_start="11:00",
            estimated_leave="13:00",
        )
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.current_activity_place.code, "SYN-A")

        self.report(self.trip, request_key="ok-2", current="13:05", place_code="SYN-A", leave="13:00", result="completed")
        self.trip.refresh_from_db()
        self.assertIsNone(self.trip.current_activity_place_id)
        self.assertIsNone(self.trip.estimated_leave_sod)

    def test_payment_unknown_differs_from_zero(self):
        self.report(self.trip, request_key="p-unknown", place_code="SYN-A", payment_unknown="1")
        payment = TripPayment.objects.get(trip=self.trip, place__code="SYN-A")
        self.assertFalse(payment.amount_known)
        self.assertIsNone(payment.amount_cents)

        # 已有事实不能通过普通报告改写（R5）
        blocked = self.report(self.trip, request_key="p-zero", place_code="SYN-A", payment_yuan="0")
        self.assertEqual(blocked.status_code, 400)
        payment.refresh_from_db()
        self.assertFalse(payment.amount_known)

        # 通过纠错把“未知”改成明确的 0 元
        fixed = self.correct(
            self.trip,
            request_key="c-zero",
            target="payment",
            target_id=payment.pk,
            field="amount_cents",
            new_value="0",
            reason="实际是免费入园",
        )
        self.assertEqual(fixed.status_code, 302)
        payment.refresh_from_db()
        self.assertTrue(payment.amount_known)
        self.assertEqual(payment.amount_cents, 0)

    def test_rest_fact_must_be_in_the_past(self):
        response = self.report(
            self.trip,
            request_key="rest-bad",
            current="12:00",
            rest_start="12:30",
            rest_end="13:00",
            rest_kind="done",
        )
        self.assertEqual(response.status_code, 400)

    def test_report_requires_request_key(self):
        self.trip.refresh_from_db()
        response = self.client.post(
            f"/execution/trips/{self.trip.pk}/report/",
            {"expected_revision": self.trip.revision, "current": "12:00"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["form_error"]["code"], "INVALID_INPUT")
        self.assertContains(response, response.context["form_error"]["message"], status_code=400)

    def test_stale_revision_on_report_is_refused(self):
        self.trip.refresh_from_db()
        stale = self.trip.revision
        self.report(self.trip, request_key="first", current="11:00")
        response = self.client.post(
            f"/execution/trips/{self.trip.pk}/report/",
            {"expected_revision": stale, "request_key": "second", "current": "12:00"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.context["form_error"]["code"], "STALE_REVISION")
        self.assertContains(response, response.context["form_error"]["message"], status_code=409)

    def test_report_failure_does_not_undo_saved_facts(self):
        self.report(self.trip, request_key="ok", current="11:00", place_code="SYN-A", arrive="10:30")
        self.assertTrue(TripVisit.objects.filter(trip=self.trip).exists())
        response = self.report(self.trip, request_key="bad", current="11:00", place_code="SYN-A", leave="12:00")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(TripVisit.objects.filter(trip=self.trip).exists())


class CorrectionTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        self.report(
            self.trip,
            request_key="v",
            current="12:30",
            place_code="SYN-A",
            arrive="11:00",
            visit_start="11:00",
            leave="12:00",
            result="completed",
        )
        self.visit = TripVisit.objects.get(trip=self.trip, place__code="SYN-A")

    def test_correction_keeps_old_and_new_values(self):
        response = self.correct(
            self.trip,
            request_key="c-1",
            target="visit",
            target_id=self.visit.pk,
            field="leave_sod",
            new_value="12:20",
            reason="手报离开时刻填错",
        )
        self.assertEqual(response.status_code, 302)
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.leave_sod, 12 * 3600 + 20 * 60)
        correction = Correction.objects.get(trip=self.trip)
        self.assertEqual(correction.field, "leave_sod")
        self.assertEqual(correction.old_value, str(12 * 3600))
        self.assertEqual(correction.new_value, str(12 * 3600 + 20 * 60))
        self.assertEqual(correction.reason, "手报离开时刻填错")

    def test_correction_requires_reason(self):
        response = self.correct(
            self.trip,
            request_key="c-2",
            target="visit",
            target_id=self.visit.pk,
            field="leave_sod",
            new_value="12:20",
            reason="",
        )
        self.assertEqual(response.status_code, 400)
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.leave_sod, 12 * 3600)

    def test_correction_invalidates_previews(self):
        self.save_draft(self.trip, "SYN-A")
        self.create_preview(self.trip, "")
        preview = Preview.objects.filter(trip=self.trip).order_by("-created_at").first()
        self.assertTrue(preview.is_valid)
        self.correct(
            self.trip,
            request_key="c-3",
            target="visit",
            target_id=self.visit.pk,
            field="result",
            new_value="left_early",
            reason="实际是中途离开",
        )
        preview.refresh_from_db()
        self.assertFalse(preview.is_valid)

    def test_correction_of_other_users_record_is_not_found(self):
        self.client.force_login(self.bob)
        response = self.correct(
            self.trip,
            request_key="c-4",
            target="visit",
            target_id=self.visit.pk,
            field="leave_sod",
            new_value="12:30",
            reason="越权尝试",
        )
        self.assertEqual(response.status_code, 404)


class FinishTests(T2TestCase):
    def test_finish_requires_in_progress_and_records_fact(self):
        trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        response = self.finish(trip)
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.status, "finished")
        self.assertIsNotNone(trip.finished_at)

    def test_finished_trip_rejects_further_writes(self):
        trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        self.finish(trip)
        trip.refresh_from_db()
        report = self.report(trip, request_key="after-finish", current="18:00")
        self.assertEqual(report.status_code, 409)
        start = self.start(trip, request_key="start-again")
        self.assertEqual(start.status_code, 409)

    def test_finish_is_idempotent_by_request_key(self):
        trip = self.adopted_started_trip(order="SYN-A", budget="50.00")
        first = self.finish(trip, request_key="finish-key")
        self.assertEqual(first.status_code, 302)
        trip.refresh_from_db()
        revision = trip.revision
        repeat = self.client.post(
            f"/execution/trips/{trip.pk}/finish/",
            {"expected_revision": revision, "request_key": "finish-key"},
        )
        self.assertEqual(repeat.status_code, 302)
