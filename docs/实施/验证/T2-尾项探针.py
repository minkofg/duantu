"""第二轮独立核验：隔离文件数据库，不修改演示库。"""
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME'] = ROOT / 'review_tail_test.sqlite3'
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.management import call_command
from django.forms.models import model_to_dict
from django.test import TransactionTestCase, RequestFactory
from django.test.runner import DiscoverRunner
from django.db import connection
from django.urls import reverse
from catalog.models import CatalogState, Place, PlaceVersion, Tag
from planning import calc_adapter
from planning.models import IdempotencyRecord
from planning.testutils import T2TestCase


class TailBusinessProbes(T2TestCase):
    def started(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(trip.status, 'in_progress')
        return trip

    def test_adoption_uses_current_final_validator(self):
        trip = self.ready_trip(rests=())
        preview = self.latest_preview(trip)
        original = calc_adapter.calculate
        def current_validator(request):
            return replace(original(request), formally_passed=False, future_hard_constraints_passed=False)
        with patch.object(calc_adapter, 'calculate', side_effect=current_validator):
            response = self.adopt(trip, preview.pk, 'tail-final-validator')
        self.assertNotEqual(response.status_code, 302, '采用未使用当前统一核算结论')
        self.assertFalse(IdempotencyRecord.objects.filter(owner=self.alice, key='tail-final-validator').exists())

    def test_correction_cannot_reopen_another_current_visit(self):
        trip = self.started()
        self.report(trip, 'tail-b-done', current='10:30', current_location_code='SYN-B', place_code='SYN-B',
                    arrive='10:00', visit_start='10:00', leave='10:30', result='completed')
        self.report(trip, 'tail-a-active', current='11:00', current_location_code='SYN-A', place_code='SYN-A',
                    arrive='10:45', visit_start='10:45', estimated_leave='12:45')
        visit = trip.visits.get(place__code='SYN-B')
        self.correct(trip, 'tail-clear-b-result', target='visit', target_id=visit.pk, field='result',
                     new_value='', reason='撤销误填结果')
        response = self.correct(trip, 'tail-reopen-b', target='visit', target_id=visit.pk, field='leave_sod',
                                new_value='', reason='撤销误填离开')
        trip.refresh_from_db()
        self.assertNotEqual(response.status_code, 302, '已有A进行中，纠错又开启B并继承A预测')
        self.assertEqual(trip.current_activity_place.code, 'SYN-A')

    def test_partial_historical_result_can_be_corrected(self):
        trip = self.started()
        response = self.report(trip, 'tail-partial-done', current='12:00', current_location_code='SYN-A',
                               place_code='SYN-A', result='completed')
        self.assertEqual(response.status_code, 302)
        visit = trip.visits.get(place__code='SYN-A')
        response = self.correct(trip, 'tail-partial-correct', target='visit', target_id=visit.pk,
                                field='result', new_value='left_early', reason='纠正实际游览结果')
        self.assertEqual(response.status_code, 302, '合法历史结果纠错被迫先虚构开始/离开时间')
        visit.refresh_from_db()
        self.assertEqual(visit.result, 'left_early')
        self.assertIsNone(visit.visit_start_sod)
        self.assertIsNone(visit.leave_sod)

    def test_known_departure_without_start_can_be_corrected(self):
        trip = self.started()
        response = self.report(trip, 'tail-known-leave', current='13:00', current_location_code='SYN-A',
                               place_code='SYN-A', leave='12:00', result='completed')
        self.assertEqual(response.status_code, 302, '已知历史离开不应强迫补编未知开始')
        visit = trip.visits.get(place__code='SYN-A')
        response = self.correct(trip, 'tail-known-leave-correct', target='visit', target_id=visit.pk,
                                field='leave_sod', new_value='12:10', reason='纠正离开时刻，开始仍未知')
        self.assertEqual(response.status_code, 302, '历史离开纠错被迫先虚构未知开始时刻')
        visit.refresh_from_db()
        self.assertEqual(visit.leave_sod, 43800)
        self.assertIsNone(visit.visit_start_sod)

    def test_overbudget_is_not_shown_as_current_valid_plan(self):
        trip = self.started()
        self.report(trip, 'tail-overpay', current='12:00', current_location_code='SYN-A', place_code='SYN-A',
                    arrive='10:00', visit_start='10:00', leave='11:00', result='completed', payment_yuan='120.00')
        self.assertNotContains(self.client.get(reverse('planning:trip_detail', args=[trip.pk])),
                               '仍是当前有效计划', status_code=200)

    def test_admin_tag_deletion_updates_revision(self):
        staff = User.objects.create_superuser('review-admin', password='temporary-test-only-123')
        self.client.force_login(staff)
        tag = Tag.objects.create(slug='tail-unused', name='尾项测试标签')
        before = CatalogState.current()
        response = self.client.post(reverse('admin:catalog_tag_delete', args=[tag.pk]), {'post': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Tag.objects.filter(pk=tag.pk).exists())
        self.assertGreater(CatalogState.current(), before, '后台删除标签未推进revision')

    def test_admin_rejects_invalid_opening_window(self):
        old = Place.objects.get(code='SYN-A').latest_version()
        request = RequestFactory().get('/admin/catalog/placeversion/add/')
        request.user = User.objects.create_superuser('review-version-admin', password='temporary-test-only-123')
        form_class = admin.site._registry[PlaceVersion].get_form(request)
        data = model_to_dict(old)
        data.pop('id', None)
        data['version_no'] = old.version_no + 1
        data['open_windows'] = '[[1,"bad"]]'
        form = form_class(data=data)
        form.is_valid()
        self.assertIn('open_windows', form.errors, '开放窗口缺少结构/数值校验')


class TailTransactionProbes(TransactionTestCase):
    def setUp(self):
        call_command('import_synthetic_catalog', verbosity=0)

    def input_file(self, mutate):
        raw = json.loads((ROOT / 'data/synthetic/SYN-DS-T0-v1.json').read_text(encoding='utf8'))
        mutate(raw)
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'review-input.json'
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf8')
        return path

    def test_import_bumps_before_data_commit(self):
        path = self.input_file(lambda raw: raw['nodes'][0].update(name='原子性探针起点'))
        original = CatalogState.bump
        observed = []
        def observe():
            observed.append(connection.in_atomic_block)
            return original()
        with patch.object(CatalogState, 'bump', side_effect=observe):
            call_command('import_synthetic_catalog', path=str(path), verbosity=0)
        self.assertTrue(observed)
        self.assertTrue(all(observed), '资料已先提交，revision在atomic外另行提交')

    def test_failed_import_rolls_back_revision(self):
        def invalid(raw):
            raw['nodes'][0]['name'] = '应被回滚的起点'
            del raw['nodes'][1]['name']
        path = self.input_file(invalid)
        before_revision = CatalogState.current()
        before_name = Place.objects.get(code='SYN-O0').name
        with self.assertRaises((KeyError, ValueError)):
            call_command('import_synthetic_catalog', path=str(path), verbosity=0)
        self.assertEqual(Place.objects.get(code='SYN-O0').name, before_name)
        self.assertEqual(CatalogState.current(), before_revision, '失败导入仍错误推进revision')


if __name__ == '__main__':
    failures = DiscoverRunner(verbosity=2, interactive=False).run_tests(['__main__.TailBusinessProbes', '__main__.TailTransactionProbes'])
    raise SystemExit(bool(failures))
