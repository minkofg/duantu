from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
from django.urls import reverse
from planning.testutils import T2TestCase
from execution.models import TripVisit,TripPayment

class QuickExecutionTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip=self.adopted_started_trip(order='SYN-A,SYN-B',budget='100.00',rests=())
    def click(self,action,key,clock='10:00:00',**extra):
        self.trip.refresh_from_db()
        data={'expected_revision':self.trip.revision,'request_key':key,'place_code':'SYN-A','quick_action':action,**extra}
        now=datetime.fromisoformat('2026-10-24T'+clock).replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.quick.timezone.localtime',return_value=now):
            return self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),data)
    def test_three_clicks_save_only_user_confirmed_facts_and_no_payment(self):
        self.assertEqual(self.click('arrive','a').status_code,302)
        visit=TripVisit.objects.get(trip=self.trip,place__code='SYN-A')
        self.assertEqual(visit.arrive_sod,36000);self.assertIsNone(visit.visit_start_sod)
        revision=self.trip.__class__.objects.get(pk=self.trip.pk).revision
        self.assertEqual(self.click('arrive','a',clock='10:02:00').status_code,302)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
        self.assertEqual(self.click('start','s',clock='10:05:00').status_code,302)
        visit.refresh_from_db();self.assertIsNone(visit.leave_sod);self.assertIsNone(visit.result)
        self.assertEqual(self.click('complete','c',clock='12:00:00').status_code,302)
        visit.refresh_from_db();self.assertEqual(visit.result,'completed');self.assertEqual(visit.leave_sod,43200)
        self.assertFalse(TripPayment.objects.filter(trip=self.trip).exists())
        response=self.client.get(reverse('execution:detail',args=[self.trip.pk]))
        self.assertEqual(response.context['quick_place'].code,'SYN-B')
    def test_cannot_start_before_arriving_or_fake_other_place(self):
        self.assertEqual(self.click('start','bad-stage').status_code,400)
        self.assertEqual(self.click('arrive','bad-place',place_code='SYN-B').status_code,400)
        self.assertFalse(self.trip.visits.exists())
    def test_early_leave_is_not_completed(self):
        self.click('arrive','a');self.click('start','s',clock='10:05:00')
        self.assertEqual(self.click('left','l',clock='10:15:00').status_code,302)
        self.assertEqual(TripVisit.objects.get(trip=self.trip,place__code='SYN-A').result,'left_early')
    def test_historical_and_future_dates_allow_one_click_without_explicit_time(self):
        planned_end = next(
            s['end_sod']
            for s in self.trip.adopted_plan.result_snapshot['segments']
            if s.get('kind') == 'visit' and s.get('node_id') == 'SYN-A'
        )
        past_clock = datetime.fromisoformat('2026-11-19T08:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.quick.timezone.localtime', return_value=past_clock):
            response = self.client.post(
                reverse('execution:quick_action', args=[self.trip.pk]),
                {'expected_revision': self.trip.revision, 'request_key': 'old-date', 'place_code': 'SYN-A', 'quick_action': 'complete'},
            )
        self.assertEqual(response.status_code, 302)
        visit = TripVisit.objects.get(trip=self.trip, place__code='SYN-A')
        self.assertEqual(visit.result, 'completed')
        self.assertEqual(visit.leave_sod, planned_end)

        future_trip = self.adopted_started_trip(order='SYN-A,SYN-B', budget='100.00', rests=())
        planned_future_end = next(
            s['end_sod']
            for s in future_trip.adopted_plan.result_snapshot['segments']
            if s.get('kind') == 'visit' and s.get('node_id') == 'SYN-A'
        )
        early_clock = datetime.fromisoformat('2026-09-01T08:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.quick.timezone.localtime', return_value=early_clock):
            response = self.client.post(
                reverse('execution:quick_action', args=[future_trip.pk]),
                {'expected_revision': future_trip.revision, 'request_key': 'future-date', 'place_code': 'SYN-A', 'quick_action': 'complete'},
            )
        self.assertEqual(response.status_code, 302)
        future_visit = TripVisit.objects.get(trip=future_trip, place__code='SYN-A')
        self.assertEqual(future_visit.result, 'completed')
        self.assertEqual(future_visit.leave_sod, planned_future_end)

    def test_same_day_allows_explicit_time_later_than_clock_and_early_time_does_not_bump_to_clock(self):
        response = self.click('complete', 'future-clock', clock='10:00:00', event_time='14:00')
        self.assertEqual(response.status_code, 302)
        visit = TripVisit.objects.get(trip=self.trip, place__code='SYN-A')
        self.assertEqual(visit.result, 'completed')
        self.assertEqual(visit.leave_sod, 14 * 3600)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, 14 * 3600)

        evening_trip = self.adopted_started_trip(order='SYN-A,SYN-B', budget='100.00', rests=())
        evening_clock = datetime.fromisoformat('2026-10-24T20:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.quick.timezone.localtime', return_value=evening_clock):
            ok = self.client.post(
                reverse('execution:quick_action', args=[evening_trip.pk]),
                {
                    'expected_revision': evening_trip.revision,
                    'request_key': 'evening-explicit-morning',
                    'place_code': 'SYN-A',
                    'quick_action': 'complete',
                    'event_time': '10:30',
                },
            )
        self.assertEqual(ok.status_code, 302)
        evening_trip.refresh_from_db()
        self.assertEqual(evening_trip.reported_current_sod, 10 * 3600 + 1800)

    def test_auto_fallback_respects_prior_visit_times_and_explicit_inversion_rejected(self):
        later_than_plan = datetime.fromisoformat('2026-11-19T08:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        planned_end = next(
            s['end_sod']
            for s in self.trip.adopted_plan.result_snapshot['segments']
            if s.get('kind') == 'visit' and s.get('node_id') == 'SYN-A'
        )
        start_sod = planned_end + 1800
        start_hhmm = f'{start_sod // 3600:02d}:{start_sod % 3600 // 60:02d}'
        self.report(self.trip, request_key='late-start', current=start_hhmm, place_code='SYN-A', visit_start=start_hhmm)
        self.trip.refresh_from_db()
        bad = self.client.post(
            reverse('execution:quick_action', args=[self.trip.pk]),
            {'expected_revision': self.trip.revision, 'request_key': 'bad-explicit', 'place_code': 'SYN-A', 'quick_action': 'complete', 'event_time': '09:50'},
        )
        self.assertEqual(bad.status_code, 400)
        with patch('execution.quick.timezone.localtime', return_value=later_than_plan):
            ok = self.client.post(
                reverse('execution:quick_action', args=[self.trip.pk]),
                {'expected_revision': self.trip.revision, 'request_key': 'auto-after-start', 'place_code': 'SYN-A', 'quick_action': 'complete'},
            )
        self.assertEqual(ok.status_code, 302)
        visit = TripVisit.objects.get(trip=self.trip, place__code='SYN-A')
        self.assertEqual(visit.leave_sod, start_sod)
        self.assertEqual(visit.result, 'completed')
    def test_foreign_user_cannot_record(self):
        self.client.force_login(self.bob)
        self.assertIn(self.click('arrive','foreign').status_code,(403,404))

    def test_optional_payment_blank_and_non_finite_are_not_saved_as_zero(self):
        self.trip.refresh_from_db()
        for key,amount in [('empty',''),('nan','NaN')]:
            response=self.client.post(reverse('execution:report',args=[self.trip.pk]),{'expected_revision':self.trip.revision,'request_key':key,'place_code':'SYN-A','record_payment':'1','payment_yuan':amount})
            self.assertEqual(response.status_code,400)
            self.assertFalse(TripPayment.objects.filter(trip=self.trip).exists())

    def test_completion_needs_no_arrival_or_start_and_replay_does_not_write(self):
        self.assertEqual(self.click('complete','one-click').status_code,302)
        visit=self.trip.visits.get(place__code='SYN-A')
        self.assertEqual(visit.result,'completed');self.assertEqual(visit.leave_sod,36000)
        self.assertIsNone(visit.arrive_sod);self.assertIsNone(visit.visit_start_sod)
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(self.click('complete','one-click',clock='10:10:00').status_code,302)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
        self.assertFalse(self.trip.payments.exists())

    def test_execution_controls_follow_the_trip_state(self):
        detail = reverse("execution:detail", args=[self.trip.pk])
        report = reverse("execution:report", args=[self.trip.pk])
        page = self.client.get(detail)
        self.assertContains(page, 'data-dialog-open="finish-dialog"')
        self.assertContains(page, 'name="record_payment" value="1"')
        self.assertNotContains(page, "trip-more-dialog")
        self.assertNotContains(page, 'id="trip-records"')
        self.assertNotContains(page, 'name="supplemental_report"')
        self.assertContains(self.client.get(reverse("planning:trip_list")), detail + "?report=1")
        report_page = self.client.get(detail + "?report=1")
        self.assertContains(report_page, 'name="supplemental_report" value="1"')
        self.assertContains(report_page, '本次行程景点')
        self.assertNotContains(report_page, 'step="1"')
        self.assertNotContains(report_page, '（不涉及）')
        self.assertNotContains(report_page, '（未确认）')
        self.assertNotContains(report_page, 'data-sc-open="1"')

        # 折叠区出错时自动展开，并保留已填写的值
        self.trip.refresh_from_db()
        bad_time = self.client.post(
            report,
            {
                "expected_revision": self.trip.revision,
                "request_key": "bad-arrive-open",
                "supplemental_report": "1",
                "place_code": "SYN-A",
                "current": "10:00",
                "arrive": "11:00",
            },
        )
        self.assertEqual(bad_time.status_code, 400)
        self.assertContains(bad_time, 'data-sc-location-card data-sc-open="1"', status_code=400)
        self.assertContains(bad_time, 'value="10:00"', status_code=400)
        self.assertContains(bad_time, 'value="11:00"', status_code=400)

        # 休息折叠区出错时自动展开，并保留已填写的休息时段与选项
        self.trip.refresh_from_db()
        bad_rest = self.client.post(
            report,
            {
                "expected_revision": self.trip.revision,
                "request_key": "bad-rest-open",
                "supplemental_report": "1",
                "rest_start": "12:30",
                "rest_end": "12:00",
                "rest_kind": "done",
                "rest_note": "午休测试",
            },
        )
        self.assertEqual(bad_rest.status_code, 400)
        self.assertContains(bad_rest, 'data-sc-rest-card data-sc-open="1"', status_code=400)
        self.assertContains(bad_rest, 'value="12:30"', status_code=400)
        self.assertContains(bad_rest, 'value="12:00"', status_code=400)
        self.assertContains(bad_rest, 'value="午休测试"', status_code=400)

        self.assertEqual(self.click("arrive", "arrived").status_code, 302)
        self.assertEqual(self.click("start", "visiting", clock="10:05:00").status_code, 302)
        self.assertContains(self.client.get(detail), "调整预计离开", count=1)
        self.trip.refresh_from_db()
        data = {"expected_revision": self.trip.revision, "request_key": "stop-payment", "place_code": "SYN-A",
                "record_payment": "1", "payment_yuan": "12.50"}
        self.assertEqual(self.client.post(report, data).status_code, 302)
        page = self.client.get(detail)
        self.assertContains(page, "12.50 元")
        self.assertContains(page, 'id="trip-records"')
        self.assertEqual(self.trip.payments.get(place__code="SYN-A").amount_cents, 1250)

        self.trip.refresh_from_db()
        response = self.client.post(reverse("execution:finish", args=[self.trip.pk]), {
            "expected_revision": self.trip.revision, "request_key": "confirm-finish",
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(detail)
        self.assertContains(page, 'id="trip-records"')
        self.assertNotContains(page, 'data-dialog-open="finish-dialog"')
        self.assertNotContains(page, "更正记录")

    def test_can_record_later_stop_without_inventing_earlier_completion(self):
        self.assertEqual(self.click('complete','later-stop',place_code='SYN-B').status_code,302)
        self.assertFalse(self.trip.visits.filter(place__code='SYN-A').exists())
        self.assertEqual(self.trip.visits.get(place__code='SYN-B').result,'completed')

    def test_reading_route_after_plan_time_does_not_create_facts(self):
        self.trip.refresh_from_db();revision=self.trip.revision
        response=self.client.get(reverse('execution:detail',args=[self.trip.pk]))
        self.assertContains(response,'当天路线');self.assertContains(response,'进度未记录')
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
        self.assertFalse(self.trip.visits.exists());self.assertFalse(self.trip.payments.exists())
        self.click('complete','mark-a')
        result=self.client.get(reverse('planning:guided_result',args=[self.trip.pk]))
        self.assertContains(result,'已保存的路线');self.assertNotContains(result,'这次暂未找到通过的路线')
        response=self.client.get(reverse('execution:map_data',args=[self.trip.pk]))
        self.assertEqual(response.status_code,200)


class AdjustmentTests(T2TestCase):
    def setUp(self):
        super().setUp()
        self.trip=self.adopted_started_trip(order='SYN-A,SYN-B',budget='100.00',rests=())

    def adjust(self,key='adjust',**extra):
        self.trip.refresh_from_db()
        data={'request_key':key,'expected_revision':self.trip.revision,'location_code':'SYN-O0','adjust_time':'10:00',**extra}
        return self.client.post(reverse('execution:adjust',args=[self.trip.pk]),data)

    def test_skip_is_only_preview_and_replay_does_not_duplicate(self):
        original_revision = self.trip.revision
        original_time = self.trip.reported_current_sod
        old_id=self.trip.adopted_plan_id
        response=self.adjust(skip_codes=['SYN-B'])
        self.assertEqual(response.status_code,302)
        preview=self.trip.previews.latest('pk')
        self.assertEqual(preview.order,['SYN-A']);self.assertTrue(preview.result_snapshot['formally_passed'])
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(revision, original_revision)
        self.assertEqual(self.trip.reported_current_sod, original_time)
        self.assertEqual(self.trip.adopted_plan_id,old_id)
        self.assertFalse(self.trip.visits.exists());self.assertFalse(self.trip.payments.exists())
        count=self.trip.previews.count()
        self.assertEqual(self.adjust(skip_codes=['SYN-B']).status_code,302)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
        self.assertEqual(self.trip.previews.count(),count)
        adopted=self.client.post(reverse('planning:guided_adopt',args=[self.trip.pk]),{'request_key':'use-adjustment','expected_revision':revision,'preview_id':preview.pk})
        self.assertEqual(adopted.status_code,302);self.assertEqual(adopted.url,reverse('execution:detail',args=[self.trip.pk]))
        self.trip.refresh_from_db();self.assertEqual(self.trip.adopted_plan.order,['SYN-A'])
        self.assertFalse(self.trip.visits.exists())

    def test_cannot_skip_must_visit_or_use_unrelated_location(self):
        self.trip.refresh_from_db();revision=self.trip.revision
        for key,extra in [('must',{'skip_codes':['SYN-A']}),('foreign-place',{'location_code':'no-place'})]:
            response=self.adjust(key=key,**extra)
            self.assertEqual(response.status_code,400)
            self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)

    def test_actual_active_visit_requires_estimate_and_location_matches(self):
        self.report(self.trip,current='10:00',place_code='SYN-A',visit_start='10:00')
        bad=self.adjust(location_code='SYN-A')
        self.assertEqual(bad.status_code,400)
        ok=self.adjust(key='longer',location_code='SYN-A',adjust_leave='11:00')
        self.assertEqual(ok.status_code,302)
        self.trip.refresh_from_db();self.assertIsNone(self.trip.estimated_leave_sod)
        self.assertIsNone(self.trip.visits.get(place__code='SYN-A').result)
        self.assertIsNone(self.trip.visits.get(place__code='SYN-A').leave_sod)

    def test_foreign_user_cannot_adjust(self):
        self.client.force_login(self.bob)
        self.assertIn(self.adjust().status_code,(403,404))

    def test_today_adjustment_uses_trip_progress_time_and_replays_stably(self):
        now=datetime.fromisoformat('2026-10-24T20:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        expected_sod = self.trip.current_condition.depart_sod
        with patch('execution.adjustment.timezone.localtime',return_value=now):
            response=self.adjust(adjust_time='', skip_codes=['SYN-B'])
        self.assertEqual(response.status_code,302)
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(self.trip.reported_current_sod,expected_sod)
        preview = self.trip.previews.latest('pk')
        self.assertEqual(preview.order, ['SYN-A'])
        self.assertTrue(preview.result_snapshot['formally_passed'])
        later=now.replace(minute=10)
        with patch('execution.adjustment.timezone.localtime',return_value=later):
            self.assertEqual(self.adjust(adjust_time='', skip_codes=['SYN-B']).status_code,302)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
        self.assertFalse(self.trip.visits.exists())

    def test_active_stop_can_be_completed_after_adopting_remaining_route(self):
        self.report(self.trip,current='10:00',place_code='SYN-A',visit_start='10:00')
        self.assertEqual(self.adjust(location_code='SYN-A',adjust_leave='12:00').status_code,302)
        self.trip.refresh_from_db();preview=self.trip.previews.latest('pk')
        self.assertNotIn('SYN-A',preview.order)
        self.assertTrue(preview.result_snapshot['formally_passed'],preview.result_snapshot['conflicts'])
        response=self.client.post(reverse('planning:guided_adopt',args=[self.trip.pk]),{'request_key':'use-active','expected_revision':self.trip.revision,'preview_id':preview.pk})
        self.assertEqual(response.status_code,302)
        page=self.client.get(response.url)
        self.assertIn('SYN-A',[s['code'] for s in page.context['pending_stops']])
        self.trip.refresh_from_db()
        completed=self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),{'request_key':'active-end','expected_revision':self.trip.revision,'place_code':'SYN-A','quick_action':'complete','event_time':'12:00'})
        self.assertEqual(completed.status_code,302)
        self.assertEqual(self.trip.visits.get(place__code='SYN-A').result,'completed')

    def test_completed_stop_is_removed_from_a_remaining_plan(self):
        from planning.services import pending_order
        self.assertEqual(self.adjust().status_code,302)
        self.trip.refresh_from_db();preview=self.trip.previews.latest('pk')
        self.adopt(self.trip,preview.pk,request_key='adopt-remaining')
        self.trip.refresh_from_db()
        response=self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),{'request_key':'after-replan','expected_revision':self.trip.revision,'place_code':'SYN-A','quick_action':'complete','event_time':'12:00'})
        self.assertEqual(response.status_code,302)
        self.trip.refresh_from_db();self.assertEqual(pending_order(self.trip),['SYN-B'])

    def test_departure_forecast_does_not_invent_actual_time_or_visit(self):
        recorded_time = self.trip.reported_current_sod
        self.assertEqual(self.adjust(adjust_leave='11:00').status_code,302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, recorded_time)
        self.assertIsNone(self.trip.estimated_leave_sod)
        self.assertFalse(self.trip.visits.exists());self.assertIsNone(self.trip.current_activity_place_id)
        preview=self.trip.previews.latest('pk')
        self.assertEqual(preview.result_snapshot['timeline_start_sod'],39600)
        self.assertEqual(self.adopt(self.trip, preview.pk, request_key='apply-forecast').status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, 36000)
        self.assertEqual(self.trip.estimated_leave_sod, 39600)
        response=self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),{'request_key':'actual-after-forecast','expected_revision':self.trip.revision,'place_code':'SYN-A','quick_action':'complete','event_time':'10:30'})
        self.assertEqual(response.status_code,302)
        self.trip.refresh_from_db();self.assertIsNone(self.trip.estimated_leave_sod)
        visit=self.trip.visits.get(place__code='SYN-A')
        self.assertEqual(visit.leave_sod,37800);self.assertIsNone(visit.visit_start_sod)

    def test_departure_before_current_time_is_rejected_without_writing(self):
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(self.adjust(adjust_leave='09:00').status_code,400)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)

    def test_future_and_historical_adjustment_allow_blank_time_and_late_same_day_time(self):
        early_now = datetime.fromisoformat('2026-09-01T08:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.adjustment.timezone.localtime', return_value=early_now):
            future_res = self.adjust(key='future-blank', adjust_time='', skip_codes=['SYN-B'])
        self.assertEqual(future_res.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, self.trip.current_condition.depart_sod)

        late_now = datetime.fromisoformat('2026-11-19T08:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.adjustment.timezone.localtime', return_value=late_now):
            hist_res = self.adjust(key='hist-blank', adjust_time='', skip_codes=['SYN-B'])
        self.assertEqual(hist_res.status_code, 302)

        same_day_now = datetime.fromisoformat('2026-10-24T10:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.adjustment.timezone.localtime', return_value=same_day_now):
            later_res = self.adjust(key='same-day-later', adjust_time='14:00', skip_codes=['SYN-B'])
        self.assertEqual(later_res.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, self.trip.current_condition.depart_sod)
        self.assertEqual(self.trip.previews.latest('pk').result_snapshot['timeline_start_sod'], 14 * 3600)

    def test_compact_report_on_non_today_allows_blank_current(self):
        self.report(self.trip, request_key='start-visit', current='10:00', place_code='SYN-A', visit_start='10:00')
        self.trip.refresh_from_db()
        res = self.client.post(
            reverse('execution:report', args=[self.trip.pk]),
            {
                'expected_revision': self.trip.revision,
                'request_key': 'compact-est-blank',
                'place_code': 'SYN-A',
                'compact_report': '1',
                'estimated_leave': '11:30',
            },
        )
        self.assertEqual(res.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.estimated_leave_sod, 11 * 3600 + 1800)

    def test_execution_detail_uses_toolbar_record_and_optional_time_without_card_record(self):
        page = self.client.get(reverse('execution:detail', args=[self.trip.pk]))
        self.assertContains(page, 'data-dialog-open="record-dialog"')
        self.assertNotContains(page, 'data-trip-action="record"')
        self.assertNotContains(page, '#place-reviews')
        self.assertNotContains(page, 'id="event-time" name="event_time" type="time" step="1" value="" required')

    def test_adjustment_reanchors_reported_time_when_no_later_actual_records_exist(self):
        self.report(self.trip, request_key='push-clock', current='15:51', current_location_code='SYN-O0')
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, 15 * 3600 + 51 * 60)

        bad = self.adjust(key='reanchor-bad-ready', adjust_time='10:00', adjust_leave='09:50', skip_codes=['SYN-B'])
        self.assertEqual(bad.status_code, 400)

        ok = self.adjust(key='reanchor-ok', adjust_time='10:00', adjust_leave='10:30', skip_codes=['SYN-B'])
        self.assertEqual(ok.status_code, 302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod, 15 * 3600 + 51 * 60)
        self.assertIsNone(self.trip.estimated_leave_sod)
        preview = self.trip.previews.latest('pk')
        self.assertTrue(preview.result_snapshot['formally_passed'])
        self.assertEqual(preview.result_snapshot['timeline_start_sod'], 10 * 3600 + 1800)

    def test_replay_displays_its_own_preview_even_after_a_newer_preview(self):
        first = self.adjust(key='first', skip_codes=['SYN-B'])
        self.assertEqual(first.status_code, 302)
        first_preview = self.trip.previews.latest('pk')
        second = self.adjust(key='second')
        self.assertEqual(second.status_code, 302)
        self.assertNotEqual(first.url, second.url)
        replay = self.adjust(key='first', skip_codes=['SYN-B'])
        self.assertEqual(replay.url, first.url)
        self.assertEqual(self.client.get(replay.url).context['display_plan'].pk, first_preview.pk)

    def test_actual_progress_makes_adjustment_preview_unadoptable(self):
        self.assertEqual(self.adjust(adjust_leave='11:00').status_code, 302)
        preview = self.trip.previews.latest('pk')
        self.report(self.trip, current='10:30', current_location_code='SYN-A')
        self.trip.refresh_from_db()
        before = (self.trip.revision, self.trip.reported_location_id, self.trip.adopted_plan_id)
        response = self.adopt(self.trip, preview.pk, request_key='stale-adjustment')
        self.assertEqual(response.status_code, 409)
        self.trip.refresh_from_db()
        self.assertEqual((self.trip.revision, self.trip.reported_location_id, self.trip.adopted_plan_id), before)

    def test_adjustment_rejects_time_earlier_than_confirmed_visit_or_rest_with_readable_hhmm(self):
        self.report(
            self.trip,
            request_key='visit-a',
            current='11:30',
            current_location_code='SYN-A',
            place_code='SYN-A',
            arrive='10:00',
            visit_start='10:05',
            leave='11:30',
            result='completed',
        )
        self.report(self.trip, request_key='push-late', current='15:51', current_location_code='SYN-A')
        bad_visit = self.adjust(
            key='before-visit',
            location_code='SYN-A',
            adjust_time='10:30',
            skip_codes=['SYN-B'],
        )
        self.assertEqual(bad_visit.status_code, 400)
        self.assertContains(bad_visit, '11:30', status_code=400)
        self.assertNotContains(bad_visit, '秒', status_code=400)

        self.report(
            self.trip,
            request_key='rest-done',
            current='15:51',
            rest_start='12:00',
            rest_end='13:00',
            rest_kind='done',
        )
        bad_rest = self.adjust(
            key='before-rest',
            location_code='SYN-A',
            adjust_time='12:30',
            skip_codes=['SYN-B'],
        )
        self.assertEqual(bad_rest.status_code, 400)
        self.assertContains(bad_rest, '13:00', status_code=400)
        self.assertNotContains(bad_rest, '秒', status_code=400)

    def test_direct_report_facts_still_rejects_backward_current_sod(self):
        from execution import services as exec_services
        from planning.errors import InvalidInput
        self.report(self.trip, request_key='set-12', current='12:00', current_location_code='SYN-O0')
        self.trip.refresh_from_db()
        with self.assertRaises(InvalidInput) as ctx:
            exec_services.report_facts(
                user=self.alice,
                trip=self.trip,
                expected_revision=self.trip.revision,
                request_key='direct-back',
                data={'current_sod': 10 * 3600},
            )
        self.assertIn('当前时刻不能回退', ctx.exception.message)
