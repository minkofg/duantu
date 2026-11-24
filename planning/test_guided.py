from django.test import TestCase
from django.urls import reverse
from .test_realdata_business import V8ImportedCatalogMixin
from .models import Trip, SearchRun, CandidateEntry

class GuidedFlowTests(V8ImportedCatalogMixin, TestCase):
    def payload(self):
        return dict(request_key='guided-test-key',trip_date='2026-10-31',origin_code='CS-START-PRESET-01',depart='09:00',deadline='18:00',budget_yuan='100',candidate_codes=['CS-REAL-26','CS-REAL-32'],must_visit_codes=['CS-REAL-26'],reservation_codes=['CS-REAL-26'],strategy='ga')
    def test_single_confirmation_without_wishlist_and_duplicate(self):
        self.client.force_login(self.user)
        before=CandidateEntry.objects.filter(owner=self.user).count()
        default_data = self.payload()
        default_data.pop('strategy')
        response=self.client.post(reverse('planning:guided_plan'),default_data)
        self.assertEqual(response.status_code,302)
        trip=Trip.objects.filter(owner=self.user).latest('pk')
        self.assertIsNotNone(trip.current_condition)
        self.assertIsNone(trip.adopted_plan)
        self.assertEqual(trip.status,'not_started')
        self.assertEqual(trip.generation_requests.get().detail['strategy'], 'ga')
        self.assertEqual(trip.current_condition.rest_intervals,[])
        self.assertEqual(CandidateEntry.objects.filter(owner=self.user).count(),before)
        result=self.client.get(response.url)
        self.assertEqual(result.status_code,200)
        self.assertContains(result,'使用这条路线')
        self.assertNotContains(result,'data-trip-action="record"')
        self.assertContains(result,reverse('catalog:place_detail',args=['CS-REAL-26'])+'#place-reviews')
        self.assertContains(result,reverse('catalog:place_detail',args=['CS-REAL-32'])+'#place-reviews')
        trip.refresh_from_db()
        adopted=self.client.post(reverse('planning:guided_adopt',args=[trip.pk]),{'preview_id':result.context['latest_preview'].pk,'expected_revision':trip.revision,'request_key':'guided-adoption-test'})
        self.assertEqual(adopted.status_code,302)
        trip.refresh_from_db();self.assertEqual(trip.status,'not_started')
        current=self.client.get(adopted.url)
        self.assertContains(current,'为你推荐的路线')
        self.assertNotContains(current,'这次暂未找到通过的路线')
        self.assertContains(current,reverse('catalog:place_detail',args=['CS-REAL-26'])+'#place-reviews')
        exec_not_started=self.client.get(reverse('execution:detail',args=[trip.pk]))
        self.assertContains(exec_not_started,reverse('catalog:place_detail',args=['CS-REAL-26'])+'#place-reviews')
        self.assertContains(exec_not_started,reverse('catalog:place_detail',args=['CS-REAL-32'])+'#place-reviews')
        self.assertNotContains(exec_not_started,'data-trip-action="record"')
        self.assertEqual(self.client.post(reverse('execution:start',args=[trip.pk]),{'expected_revision':trip.revision,'request_key':'guided-start-review-check'}).status_code,302)
        exec_running=self.client.get(reverse('execution:detail',args=[trip.pk]))
        self.assertContains(exec_running,'data-dialog-open="record-dialog"')
        self.assertContains(exec_running,'data-trip-action="time"')
        self.assertContains(exec_running,'data-trip-action="skip"')
        self.assertNotContains(exec_running,'data-trip-action="record"')
        self.assertContains(exec_running,reverse('catalog:place_detail',args=['CS-REAL-26'])+'#place-reviews')
        trip.refresh_from_db()
        self.assertEqual(self.client.post(reverse('execution:finish',args=[trip.pk]),{'expected_revision':trip.revision,'request_key':'guided-finish-review-check'}).status_code,302)
        exec_finished=self.client.get(reverse('execution:detail',args=[trip.pk]))
        self.assertContains(exec_finished,reverse('catalog:place_detail',args=['CS-REAL-26'])+'#place-reviews')
        self.assertNotContains(exec_finished,'data-trip-action="record"')
        self.assertEqual(len(self.client.get(reverse('planning:guided_map',args=[trip.pk])).json()['payload']['points']),3)
        count=Trip.objects.count();runs=SearchRun.objects.count()
        repeat=self.client.post(reverse('planning:guided_plan'),self.payload())
        self.assertEqual(repeat.status_code,302)
        self.assertEqual(Trip.objects.count(),count);self.assertEqual(SearchRun.objects.count(),runs)
        changed=self.payload();changed['budget_yuan']='99'
        self.client.post(reverse('planning:guided_plan'),changed)
        self.assertEqual(Trip.objects.count(),count)
    def test_invalid_selection_preserves_input_without_trip_creation(self):
        self.client.force_login(self.user);before=Trip.objects.count()
        data=self.payload();data['must_visit_codes']=['NOT-SELECTED']
        response=self.client.post(reverse('planning:guided_plan'),data)
        self.assertEqual(response.status_code,200);self.assertContains(response,'必去')
        self.assertEqual(Trip.objects.count(),before)
    def test_management_pages_require_staff(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('planning:validation_index')).status_code,302)
        self.user.is_staff=True;self.user.save()
        response=self.client.get(reverse('planning:validation_index'))
        self.assertEqual(response.status_code,200)

    def test_ai_unavailable_still_generates_without_paid_calls(self):
        self.client.force_login(self.user)
        from unittest.mock import patch
        from aiadapter.config import AiConfig
        data=self.payload();data['strategy']='ai';data['request_key']='blocked-ai-guided'
        with patch('planning.ai_services.load_config',return_value=AiConfig()):
            response=self.client.post(reverse('planning:guided_plan'),data)
        self.assertEqual(response.status_code,302)
        trip=Trip.objects.filter(owner=self.user).latest('pk')
        self.assertTrue(trip.search_runs.exists())
        self.assertIsNone(trip.adopted_plan)

    def test_strategy_filter_and_passed_metrics(self):
        from . import stats_services
        self.client.force_login(self.user)
        self.client.post(reverse('planning:guided_plan'),self.payload())
        ga=list(stats_services.filter_requests(owner=self.user,strategy='ga'))
        self.assertEqual(len(ga),1)
        self.assertEqual(list(stats_services.filter_requests(owner=self.user,strategy='ai_ga')),[])
        summary=stats_services.summarise(ga)
        self.assertEqual(summary['route_metrics']['count'],1)
        metrics={v['key']:v for v in summary['route_metrics']['fields']}
        self.assertEqual(metrics['ticket_cents']['n'],1)
        self.assertEqual(metrics['ticket_cents']['mean'],0)
        self.assertEqual(metrics['planned_count']['mean'],2)
        self.user.is_staff=True;self.user.save()
        response=self.client.get(reverse('planning:stats_dashboard'),{'strategy':'ga'})
        self.assertContains(response,'累计门票（分）')
        self.assertContains(response,'AI初始化GA')

    def test_foreign_trip_cannot_be_read_or_adopted(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(self.user)
        self.client.post(reverse('planning:guided_plan'),self.payload())
        trip=Trip.objects.filter(owner=self.user).latest('pk')
        other=get_user_model().objects.create_user(username='guided-other',password='Only-Test-772!')
        self.client.force_login(other)
        for endpoint in ('guided_edit','guided_result'):
            self.assertIn(self.client.get(reverse('planning:'+endpoint,args=[trip.pk])).status_code,(403,404))
        self.assertIn(self.client.post(reverse('planning:guided_adopt',args=[trip.pk]),{}).status_code,(403,404))

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
class GuidedBrowserTests(V8ImportedCatalogMixin,StaticLiveServerTestCase):
    def test_complete_browser_flow(self):
        import subprocess,json,os
        from pathlib import Path
        from django.conf import settings
        from django.core.management import call_command
        from io import StringIO
        from .test_realdata_business import TEST_PASSWORD
        self.user.is_staff=True;self.user.save()
        call_command('seed_example_routes', stdout=StringIO())
        artifact_name='route-map-20261105' if os.environ.get('TRAVEL_CAPTURE_LIVE_MAP') == '1' else 'planner-20261104'
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from maps.config import AmapConfig
        map_config = AmapConfig(map_enabled=True, js_api_key="synthetic-browser-key",
                                js_security_code="synthetic-browser-security", load_state="ok")
        with TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            out = Path(os.environ["TRAVEL_TEST_ARTIFACTS"]) / artifact_name if os.environ.get("TRAVEL_TEST_ARTIFACTS") else tmp_root / artifact_name
            out.mkdir(parents=True, exist_ok=True)
            batch_id = "realdata-formal-20261102T203912-069b98"
            batch_dir = tmp_root / batch_id
            batch_dir.mkdir(parents=True, exist_ok=True)
            (batch_dir / "冻结-第一步-请求前.json").write_text(json.dumps({"params": {}, "model_request": {}, "rules": {}}), encoding="utf-8")
            (batch_dir / "汇总.json").write_text(json.dumps({"denominator": {"planned_logical_runs": 200}, "model": {"cost": {}}}), encoding="utf-8")
            records = [
                {
                    "kind": "complete",
                    "task_id": f"T{task_idx:02d}",
                    "seed": seed,
                    "group": group,
                    "group_label": group,
                    "formally_passed": True,
                    "quality": {"drive_seconds": 60},
                    "timing": {"search_ms": 100 if group == "random" else 50},
                    "stop_reason": "budget_exhausted",
                }
                for task_idx in range(1, 11)
                for seed in range(10)
                for group in ("random", "fixture")
            ]
            (batch_dir / "逐条运行.jsonl").write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")
            with (
                patch("maps.config.load_config", return_value=map_config),
                patch("planning.validation_views.batches", return_value={batch_id: batch_dir}),
            ):
                run=subprocess.run(['node',str(Path(settings.BASE_DIR)/'planning/guided_browser.cjs'),self.live_server_url,self.user.username,TEST_PASSWORD,str(out)],capture_output=True,text=True,encoding='utf8',timeout=160)
        self.assertEqual(run.returncode,0,run.stdout+' '+run.stderr)
        if os.environ.get('TRAVEL_CAPTURE_LIVE_MAP') == '1':
            print(run.stdout.strip())
        self.assertTrue(json.loads(run.stdout.strip().splitlines()[-1])['passed'])
        trip=Trip.objects.get(owner=self.user, status='finished')
        self.assertIsNotNone(trip.adopted_plan)
        visit=trip.visits.get(place__code='CS-REAL-26')
        self.assertEqual(visit.result,'completed')
        self.assertIsNone(visit.arrive_sod);self.assertIsNone(visit.visit_start_sod)
        self.assertEqual(trip.visits.count(),1)
        self.assertEqual(trip.payments.get(place__code='CS-REAL-26').amount_cents, 0)
        self.assertEqual(trip.adopted_plan.order,[])

from django.test import SimpleTestCase
class MissingMetricTests(SimpleTestCase):
    def test_unknown_route_metrics_remain_missing_not_zero(self):
        from types import SimpleNamespace
        from .stats_services import route_metrics
        result=route_metrics([SimpleNamespace(search_run=None)])
        self.assertEqual(result['count'],1)
        for metric in result['fields']:
            self.assertEqual(metric['n'],0)
            self.assertEqual(metric['missing'],1)
            self.assertIsNone(metric['mean'])


from .testutils import T2TestCase
class RoutePresentationTests(T2TestCase):
    def test_saved_route_card_keeps_its_ticket_version_after_catalog_update(self):
        from catalog.models import Place, PlaceVersion
        from .presentation import route_cards
        trip=self.adopted_started_trip(order='SYN-A,SYN-B',rests=(),budget='100')
        place=Place.objects.get(code='SYN-A');old=place.latest_version()
        data={f.name:getattr(old,f.name) for f in PlaceVersion._meta.fields if f.name not in {'id','place','created_at'}}
        data.update(version_no=old.version_no+1,ticket_cents=9900)
        PlaceVersion.objects.create(place=place,**data)
        card=next(row for row in route_cards(trip,trip.adopted_plan) if row.get('code')=='SYN-A')
        self.assertEqual(card['version'].pk,old.pk)
        self.assertEqual(card['version'].ticket_cents,3000)
        self.assertTrue(card['can_record']);self.assertFalse(card['can_skip'])

    def test_execution_map_keeps_confirmed_position_without_duplicate_origin(self):
        from .guided_views import _map_payload
        trip=self.adopted_started_trip(order='SYN-A,SYN-B',rests=(),budget='100')
        def codes(order):
            payload=_map_payload(trip,order)
            return [p['code'] for p in payload['points']+payload['unlocatable']]
        initial=codes(['SYN-A','SYN-B'])
        self.assertEqual(len(initial),len(set(initial)))
        self.report(trip,current='12:00',current_location_code='SYN-A',place_code='SYN-A',leave='12:00',result='completed')
        trip.refresh_from_db();remaining=codes(['SYN-B'])
        self.assertEqual(set(remaining),{'SYN-O0','SYN-A','SYN-B'})
        self.assertEqual(len(remaining),3)

    def test_editing_keeps_all_confirmed_interest_tags(self):
        trip=self.adopted_started_trip(order='SYN-A,SYN-B',rests=(),budget='100')
        response=self.client.get(reverse('planning:guided_edit',args=[trip.pk]))
        self.assertEqual(set(response.context['interest_values']),set(trip.current_condition.interest_tags))

    def test_route_cards_review_eligibility_excludes_synthetic_origin_and_non_plannable_stops(self):
        from catalog.models import Place, PlaceKind, VerificationStatus
        from .presentation import route_cards
        trip = self.adopted_started_trip(order='SYN-A,SYN-B', rests=(), budget='100')
        cards = route_cards(trip, trip.adopted_plan)
        self.assertFalse(any(card.get('can_review') for card in cards))

        real = Place.objects.create(
            code='REAL-REV-OK', name='真实可评价点', kind=PlaceKind.ATTRACTION,
            is_enabled=True, planning_allowed=True, is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        pending = Place.objects.create(
            code='REAL-REV-PEND', name='待核实测试点', kind=PlaceKind.ATTRACTION,
            is_enabled=True, planning_allowed=True, is_synthetic=False,
            verification_status=VerificationStatus.PENDING,
        )
        disabled = Place.objects.create(
            code='REAL-REV-DIS', name='停用测试点', kind=PlaceKind.ATTRACTION,
            is_enabled=False, planning_allowed=True, is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        unplannable = Place.objects.create(
            code='REAL-REV-UNP', name='不可规划测试点', kind=PlaceKind.ATTRACTION,
            is_enabled=True, planning_allowed=False, is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        plan = trip.adopted_plan
        plan.order = ['REAL-REV-OK', 'REAL-REV-PEND', 'REAL-REV-DIS', 'REAL-REV-UNP']
        plan.result_snapshot = {
            'segments': [
                {'kind': 'visit', 'node_id': code, 'start_sod': 36000, 'end_sod': 39600}
                for code in (*plan.order, 'SYN-O0', 'SYN-A')
            ]
        }
        plan.save(update_fields=['order', 'result_snapshot'])
        cards_by_code = {c.get('code'): c for c in route_cards(trip, plan) if c.get('code')}
        self.assertTrue(cards_by_code['REAL-REV-OK']['can_review'])
        self.assertFalse(cards_by_code['REAL-REV-PEND']['can_review'])
        self.assertFalse(cards_by_code['REAL-REV-DIS']['can_review'])
        self.assertFalse(cards_by_code['REAL-REV-UNP']['can_review'])
        self.assertFalse(cards_by_code['SYN-O0']['can_review'])
        self.assertFalse(cards_by_code['SYN-A']['can_review'])
        detail = self.client.get(reverse('execution:detail', args=[trip.pk]))
        self.assertContains(detail, reverse('catalog:place_detail', args=['REAL-REV-OK']) + '#place-reviews')
        self.assertNotContains(detail, reverse('catalog:place_detail', args=['REAL-REV-PEND']) + '#place-reviews')
        self.assertNotContains(detail, reverse('catalog:place_detail', args=['SYN-O0']) + '#place-reviews')
        self.assertNotContains(detail, reverse('catalog:place_detail', args=['SYN-A']) + '#place-reviews')
