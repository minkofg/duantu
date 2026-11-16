"""独立Django入口探针；仅使用单独测试库。"""
import sys, os
from unittest.mock import patch
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t3_independent.sqlite3'
from django.test.runner import DiscoverRunner
from django.urls import reverse
from planning.testutils import T2TestCase
from planning import search_services
from planning.models import SearchRun
from planning.models import Trip
from planning import calc_adapter
from catalog.models import Place

class SearchBusinessProbes(T2TestCase):
    def search(self,trip,key='independent-t3',**extras):
        trip.refresh_from_db()
        payload=dict(expected_revision=trip.revision,request_key=key,seed=7,
          population=20,elites=2,tournament_size=3,max_generations=5,max_submissions=100,
          crossover_rate='.8',mutation_rate='.2',wall_clock_limit_seconds='20')
        payload.update(extras)
        return self.client.post(reverse('planning:ga_search',args=[trip.pk]),payload)

    def run_for(self,trip):return SearchRun.objects.filter(trip=trip).latest('pk')

    def test_initial_preview_then_adopt_and_idempotency(self):
        trip=self.ready_trip(rests=())
        response=self.search(trip)
        self.assertEqual(response.status_code,302)
        run=self.run_for(trip)
        self.assertEqual(run.status,'succeeded')
        self.assertIsNotNone(run.preview_id)
        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id,'GA自动采用了方案')
        with patch.object(search_services,'run_measured_search',side_effect=AssertionError('重放又搜索')):
            self.assertEqual(self.search(trip).status_code,302)
        self.assertEqual(SearchRun.objects.filter(trip=trip).count(),1)
        self.assertEqual(self.adopt(trip,run.preview_id,'adopt-independent-t3').status_code,302)

    def test_no_forecast_does_not_claim_success(self):
        trip=self.adopted_started_trip(rests=())
        self.assertEqual(self.report(trip,'active-a-no-forecast',current='11:00',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00').status_code,302)
        self.assertEqual(self.search(trip).status_code,302)
        run=self.run_for(trip)
        self.assertNotEqual(run.status,'succeeded','活动缺预测时GA仍声称成功')
        self.assertFalse(run.preview_id and run.preview.result_snapshot.get('formally_passed'))
        trip.refresh_from_db()
        self.assertIsNone(trip.estimated_leave_sod)
        self.assertEqual(trip.visits.get(place__code='SYN-A').visit_start_sod,36000)

    def test_left_early_mandatory_is_not_dropped(self):
        trip=self.adopted_started_trip(rests=())
        self.assertEqual(self.report(trip,'left-a',current='11:00',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',leave='11:00',result='left_early',payment_yuan='30').status_code,302)
        self.assertEqual(self.search(trip).status_code,302)
        run=self.run_for(trip)
        self.assertNotEqual(run.status,'succeeded','中途离开必去景点被从搜索要求里静默删掉')
        self.assertFalse(run.preview_id and run.preview.result_snapshot.get('formally_passed'))
        trip.refresh_from_db()
        self.assertIn('SYN-A',trip.current_condition.must_visit_codes)

    def test_finished_trip_rejects_search(self):
        trip=self.adopted_started_trip(rests=())
        self.assertEqual(self.finish(trip).status_code,302)
        response=self.search(trip)
        self.assertNotEqual(response.status_code,302,'已结束行程仍生成新方案')
        self.assertEqual(SearchRun.objects.filter(trip=trip).count(),0)

    def test_other_user_cannot_search_or_read_runs(self):
        trip=self.ready_trip(rests=())
        self.assertEqual(self.search(trip).status_code,302)
        run=self.run_for(trip)
        self.client.force_login(self.bob)
        self.assertEqual(self.search(trip,key='other-user').status_code,404)
        self.assertEqual(self.client.get(reverse('planning:ga_run_detail',args=[trip.pk,run.pk])).status_code,404)

    def test_catalog_changes_during_snapshot_cannot_produce_success(self):
        trip=self.ready_trip(rests=())
        original=calc_adapter._node_from
        changed=[]
        def disable_after_read(place,version,tags=None):
            result=original(place,version,tags)
            if place.code=='SYN-A' and not changed:
                place.is_enabled=False
                place.save(update_fields=['is_enabled'])
                changed.append(place.code)
            return result
        with patch.object(calc_adapter,'_node_from',side_effect=disable_after_read):
            response=self.search(trip)
        self.assertEqual(changed,['SYN-A'])
        if response.status_code==302:
            self.assertNotEqual(self.run_for(trip).status,'succeeded','混合资料快照被保存成成功运行')
        else:self.assertLess(response.status_code,500)

    def test_replay_after_initial_plan_is_started_returns_original_success(self):
        trip=self.ready_trip(rests=())
        self.assertEqual(self.search(trip,key='cross-state-replay').status_code,302)
        run=self.run_for(trip)
        self.assertEqual(self.adopt(trip,run.preview_id,'cross-state-adopt').status_code,302)
        self.assertEqual(self.start(trip,'cross-state-start').status_code,302)
        with patch.object(search_services,'run_measured_search',side_effect=AssertionError('状态改变后的重放又搜索')):
            self.assertEqual(self.search(trip,key='cross-state-replay').status_code,302,'幂等载荷混入当前mode，状态变化后重放不再返回原成功')
        self.assertEqual(SearchRun.objects.filter(trip=trip).count(),1)

    def test_same_key_different_trip_never_causes_server_error(self):
        first=self.ready_trip(rests=())
        second=self.ready_trip(rests=())
        self.assertEqual(self.search(first,key='same-key-other-trip').status_code,302)
        self.client.raise_request_exception=False
        response=self.search(second,key='same-key-other-trip')
        self.assertLess(response.status_code,500,'SearchRun唯一键与行程scope不一致，跨行程同键导致500')

    def test_unstarted_trip_with_search_record_can_still_be_deleted(self):
        trip=self.ready_trip(rests=())
        self.assertEqual(self.search(trip).status_code,302)
        trip.refresh_from_db()
        self.client.raise_request_exception=False
        response=self.client.post(reverse('planning:delete',args=[trip.pk]),{'expected_revision':trip.revision})
        self.assertEqual(response.status_code,302,'SearchRun对条件版本PROTECT导致未开始草稿无法删除')
        self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())

    def test_persisted_remaining_input_survives_fact_and_catalog_changes(self):
        import copy
        trip=self.adopted_started_trip(rests=())
        self.assertEqual(self.report(trip,'snapshot-active',current='10:30',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',estimated_leave='12:00').status_code,302)
        self.assertEqual(self.search(trip,key='snapshot-run').status_code,302)
        run=self.run_for(trip)
        self.assertEqual(run.status,'succeeded')
        saved=copy.deepcopy(run.input_snapshot)
        self.assertTrue(saved)
        self.assertTrue(run.used_versions)
        self.assertTrue(run.used_legs)
        self.assertEqual(self.report(trip,'snapshot-finish-a',current='12:00',current_location_code='SYN-A',place_code='SYN-A',leave='12:00',result='completed',payment_yuan='60').status_code,302)
        place=Place.objects.get(code='SYN-B');place.is_enabled=False;place.save(update_fields=['is_enabled'])
        with patch.object(calc_adapter,'build_snapshot',side_effect=AssertionError('重放读了当前资料')),patch.object(calc_adapter,'build_execution',side_effect=AssertionError('重放读了当前事实')):
            replay=search_services.replay_search_run(run=run)
        self.assertTrue(replay['matches_route'],replay)
        self.assertTrue(replay['matches_status'],replay)
        self.assertTrue(all(replay['counts_match'].values()),replay)
        run.refresh_from_db();self.assertEqual(run.input_snapshot,saved)

if __name__=='__main__':
    raise SystemExit(bool(DiscoverRunner(verbosity=2,interactive=False).run_tests(['__main__.SearchBusinessProbes'])))
