"""真实HTTP入口：重投不能抹去原请求的已结束结果。"""
import importlib.util,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('t5_bootstrap',Path(__file__).with_name('T5-独立业务探针.py'))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.conf import settings
from django.test.runner import DiscoverRunner
from django.urls import reverse
from planning.testutils import T2TestCase
from planning.models import GenerationRequest,SearchRun

class TerminalTests(T2TestCase):
    def setup_request(self,key):
        trip=self.ready_trip(rests=());trip.refresh_from_db()
        data={'request_key':key,'expected_revision':trip.revision,'seed':'7','population':'16',
              'max_generations':'2','max_submissions':'60'}
        return trip,reverse('planning:ga_search',args=[trip.pk]),data

    def test_invalid_replay_cannot_erase_success(self):
        trip,url,data=self.setup_request('success-kept')
        self.assertEqual(self.client.post(url,data).status_code,302)
        row=GenerationRequest.objects.get(trip=trip,request_key=data['request_key'])
        self.assertEqual(row.status,'passed');original=row.search_run_id
        invalid=dict(data);invalid.pop('expected_revision')
        self.assertLess(self.client.post(url,invalid).status_code,500)
        row.refresh_from_db();self.assertEqual(row.status,'passed');self.assertEqual(row.search_run_id,original)

    def test_new_confirmation_cannot_rewrite_old_failed_request(self):
        trip,url,data=self.setup_request('failure-kept')
        invalid=dict(data);invalid.pop('expected_revision')
        self.assertGreaterEqual(self.client.post(url,invalid).status_code,400)
        row=GenerationRequest.objects.get(trip=trip,request_key=data['request_key'])
        self.assertEqual(row.status,'input_error')
        self.confirm(trip,budget='60.00',rests=());trip.refresh_from_db()
        data['expected_revision']=trip.revision
        self.client.post(url,data)
        row.refresh_from_db();self.assertEqual(row.status,'input_error')
        self.assertFalse(SearchRun.objects.filter(trip=trip,request_key=data['request_key']).exists())

    def test_completed_search_without_feasible_route_is_not_passed(self):
        trip,url,data=self.setup_request('zero-budget-no-feasible')
        self.confirm(trip,budget='0.00',rests=());trip.refresh_from_db()
        data['expected_revision']=trip.revision
        self.assertEqual(self.client.post(url,data).status_code,302)
        run=SearchRun.objects.get(trip=trip,request_key=data['request_key'])
        self.assertEqual(run.status,'no_feasible')
        row=GenerationRequest.objects.get(trip=trip,request_key=data['request_key'])
        self.assertEqual(row.status,'no_feasible')

    def test_missing_request_key_is_recorded_as_input_error(self):
        trip,url,data=self.setup_request('will-be-removed');data.pop('request_key')
        self.assertEqual(self.client.post(url,data).status_code,400)
        rows=GenerationRequest.objects.filter(trip=trip,owner=self.alice)
        self.assertEqual(rows.count(),1);self.assertEqual(rows.get().status,'input_error')
        self.assertFalse(SearchRun.objects.filter(trip=trip).exists())

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(TerminalTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_terminal.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
