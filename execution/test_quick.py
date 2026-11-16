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
    def test_historical_date_requires_explicit_time(self):
        response=self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),{'expected_revision':self.trip.revision,'request_key':'old-date','place_code':'SYN-A','quick_action':'arrive'})
        self.assertEqual(response.status_code,400);self.assertContains(response,'请选择该日的实际时间',status_code=400)
        self.assertFalse(self.trip.visits.exists())
    def test_future_actual_time_rejected(self):
        self.assertEqual(self.click('arrive','future',event_time='11:00').status_code,400)
        self.assertFalse(self.trip.visits.exists())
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
        self.assertContains(self.client.get(detail + "?report=1"), 'name="supplemental_report" value="1"')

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
        old_id=self.trip.adopted_plan_id
        response=self.adjust(skip_codes=['SYN-B'])
        self.assertEqual(response.status_code,302)
        preview=self.trip.previews.latest('pk')
        self.assertEqual(preview.order,['SYN-A']);self.assertTrue(preview.result_snapshot['formally_passed'])
        self.trip.refresh_from_db();revision=self.trip.revision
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
        self.trip.refresh_from_db();self.assertEqual(self.trip.estimated_leave_sod,39600)
        self.assertIsNone(self.trip.visits.get(place__code='SYN-A').result)
        self.assertIsNone(self.trip.visits.get(place__code='SYN-A').leave_sod)

    def test_foreign_user_cannot_adjust(self):
        self.client.force_login(self.bob)
        self.assertIn(self.adjust().status_code,(403,404))

    def test_today_adjustment_uses_current_time_and_replays_stably(self):
        now=datetime.fromisoformat('2026-10-24T10:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('execution.adjustment.timezone.localtime',return_value=now):
            response=self.adjust(adjust_time='')
        self.assertEqual(response.status_code,302)
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(self.trip.reported_current_sod,36000)
        later=now.replace(minute=10)
        with patch('execution.adjustment.timezone.localtime',return_value=later):
            self.assertEqual(self.adjust(adjust_time='').status_code,302)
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
        self.assertEqual(self.adjust(adjust_leave='11:00').status_code,302)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.reported_current_sod,36000)
        self.assertEqual(self.trip.estimated_leave_sod,39600)
        self.assertFalse(self.trip.visits.exists());self.assertIsNone(self.trip.current_activity_place_id)
        preview=self.trip.previews.latest('pk')
        self.assertEqual(preview.result_snapshot['timeline_start_sod'],39600)
        response=self.client.post(reverse('execution:quick_action',args=[self.trip.pk]),{'request_key':'actual-after-forecast','expected_revision':self.trip.revision,'place_code':'SYN-A','quick_action':'complete','event_time':'10:30'})
        self.assertEqual(response.status_code,302)
        self.trip.refresh_from_db();self.assertIsNone(self.trip.estimated_leave_sod)
        visit=self.trip.visits.get(place__code='SYN-A')
        self.assertEqual(visit.leave_sod,37800);self.assertIsNone(visit.visit_start_sod)

    def test_departure_before_current_time_is_rejected_without_writing(self):
        self.trip.refresh_from_db();revision=self.trip.revision
        self.assertEqual(self.adjust(adjust_leave='09:00').status_code,400)
        self.trip.refresh_from_db();self.assertEqual(self.trip.revision,revision)
