"""编排助手独立验收：隔离文件SQLite，通过Django入口验证已确认合同。"""
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME'] = ROOT / 'review_test.sqlite3'
from django.test.runner import DiscoverRunner
from django.contrib import admin
from django.test import RequestFactory
from django.urls import reverse
from catalog.admin import PlaceAdmin
from catalog.models import CatalogState, Place, PlaceVersion
from execution.models import Correction, TripPayment
from planning.models import PlanKind
from planning.testutils import T2TestCase, seed_candidates
from planning import services as planning_services
from execution import services as execution_services


class ReviewProbes(T2TestCase):
    def started(self, **kwargs):
        trip = self.adopted_started_trip(rests=(), **kwargs)
        self.assertEqual(trip.status, 'in_progress')
        return trip

    def test_admin_disable_blocks_adoption(self):
        trip = self.ready_trip(rests=())
        preview = self.latest_preview(trip)
        place = Place.objects.get(code='SYN-A')
        place.is_enabled = False
        request = RequestFactory().post('/admin/catalog/place/change/')
        request.user = self.alice
        PlaceAdmin(Place, admin.site).save_model(request, place, None, True)
        response = self.adopt(trip, preview.pk, 'review-disabled')
        self.assertNotEqual(response.status_code, 302, '已停用景点的旧预览仍成功采用')
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())

    def test_adoption_rechecks_catalog_after_validation(self):
        trip = self.ready_trip(rests=())
        preview = self.latest_preview(trip)
        original = planning_services._ensure_preview_usable
        injected = False
        def interleave(*args, **kwargs):
            nonlocal injected
            original(*args, **kwargs)
            if not injected:
                injected = True
                CatalogState.bump()  # 仅外层第一次；CAS取得写锁后不虚构外部写入
        with patch.object(planning_services, '_ensure_preview_usable', side_effect=interleave):
            response = self.adopt(trip, preview.pk, 'review-race')
        self.assertNotEqual(response.status_code, 302, '资料依赖变化后仍提交旧预览')
        self.assertFalse(trip.plans.filter(kind=PlanKind.ADOPTED).exists())

    def test_start_rechecks_catalog_after_calculation(self):
        trip = self.ready_trip(rests=())
        self.adopt(trip, self.latest_preview(trip).pk, 'review-adopt')
        original = execution_services.run_calculation
        def interleave(*args, **kwargs):
            result = original(*args, **kwargs)
            CatalogState.bump()
            return result
        with patch.object(execution_services, 'run_calculation', side_effect=interleave):
            response = self.start(trip, 'review-start-race')
        self.assertNotEqual(response.status_code, 302, '核算后资料已变化仍开始执行')
        trip.refresh_from_db()
        self.assertEqual(trip.status, 'not_started')

    def test_changed_condition_cannot_start_old_plan(self):
        trip = self.ready_trip(rests=())
        self.adopt(trip, self.latest_preview(trip).pk, 'review-adopt')
        self.confirm(trip, budget='1.00', rests=())
        response = self.start(trip, 'review-current-condition')
        self.assertNotEqual(response.status_code, 302, '当前预算已改1元，仍用旧50元条件开始')

    def test_frozen_remaining_can_adopt_after_unrelated_price_update(self):
        trip = self.started()
        self.report(trip, 'review-complete', current='12:00', current_location_code='SYN-A',
                    place_code='SYN-A', arrive='10:00', visit_start='10:00', leave='11:00', result='completed')
        latest = Place.objects.get(code='SYN-A').latest_version()
        latest.pk = None
        latest._state.adding = True
        latest.version_no += 1
        latest.ticket_cents = 4000
        latest.save()
        CatalogState.bump()
        response = self.create_preview(trip, 'SYN-B')
        self.assertEqual(response.status_code, 302)
        preview = self.latest_preview(trip)
        self.assertTrue(preview.result_snapshot['formally_passed'])
        response = self.adopt(trip, preview.pk, 'review-frozen')
        self.assertEqual(response.status_code, 302, '执行中冻结资料生成的有效预览被最新票价永久阻断')

    def test_regular_report_cannot_overwrite_fact(self):
        trip = self.started()
        self.report(trip, 'review-first', current='14:00', current_location_code='SYN-A', place_code='SYN-A',
                    arrive='10:00', visit_start='10:00', leave='13:00', result='completed')
        response = self.report(trip, 'review-overwrite', current='14:00', place_code='SYN-A',
                               leave='12:00', result='left_early')
        visit = trip.visits.get(place__code='SYN-A')
        self.assertNotEqual(response.status_code, 302, '普通报告静默改写既有结果，未经过纠错')
        self.assertEqual((visit.leave_sod, visit.result), (46800, 'completed'))

    def test_reported_time_cannot_move_back_without_correction(self):
        trip = self.started()
        self.report(trip, 'review-clock-forward', current='14:00')
        response = self.report(trip, 'review-clock-back', current='10:00')
        self.assertNotEqual(response.status_code, 302, '普通报告使当前时刻回退4小时')

    def test_correction_rejects_inconsistent_actual_times(self):
        trip = self.started()
        self.report(trip, 'review-visit', current='12:00', current_location_code='SYN-A', place_code='SYN-A',
                    arrive='10:00', visit_start='10:00', leave='11:00', result='completed')
        visit = trip.visits.get(place__code='SYN-A')
        response = self.correct(trip, 'review-invalid-correction', target='visit', target_id=visit.pk,
                                field='visit_start_sod', new_value='14:00', reason='验收非法纠错')
        self.assertNotEqual(response.status_code, 302, '纠错保存了14点开始但11点离开且当前12点的矛盾事实')
        visit.refresh_from_db()
        self.assertEqual(visit.visit_start_sod, 36000)
        self.assertFalse(Correction.objects.filter(trip=trip).exists())

    def test_correction_cannot_leave_known_payment_null(self):
        trip = self.started()
        self.report(trip, 'review-pay', current='12:00', place_code='SYN-A', payment_yuan='30.00')
        payment = TripPayment.objects.get(trip=trip)
        self.correct(trip, 'review-empty-pay', target='payment', target_id=payment.pk,
                     field='amount_cents', new_value='', reason='验收空金额')
        payment.refresh_from_db()
        self.assertFalse(payment.amount_known and payment.amount_cents is None, '产生已知但金额为NULL的非法付款')
        self.assertEqual(self.client.get(reverse('execution:detail', args=[trip.pk])).status_code, 200)

    def test_started_visit_without_forecast_is_preserved(self):
        seed_candidates(self.alice, must_visit=('SYN-B',))
        trip = self.started()
        self.report(trip, 'review-active-no-forecast', current='11:00', current_location_code='SYN-A',
                    place_code='SYN-A', arrive='10:00', visit_start='10:00')
        trip.refresh_from_db()
        self.create_preview(trip, 'SYN-B')
        preview = self.latest_preview(trip)
        self.assertFalse(preview.result_snapshot['formally_passed'], '未结束且无预计离开活动被丢弃，后续方案直接通过')


if __name__ == '__main__':
    failures = DiscoverRunner(verbosity=2, interactive=False).run_tests(['__main__.ReviewProbes'])
    raise SystemExit(bool(failures))
