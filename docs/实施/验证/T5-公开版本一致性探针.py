"""发布准备期间发生真实条件变更，以及公开版本原地改写边界。"""
import importlib.util,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('t5_bootstrap',Path(__file__).with_name('T5-独立业务探针.py'))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.conf import settings
from django.test import Client
from django.test.runner import DiscoverRunner
from django.core.exceptions import ValidationError
from planning.errors import DomainError
from planning.models import Trip
from planning.testutils import T2TestCase,confirm
from sharing import services
from sharing.models import PublicRoute

class ConsistencyTests(T2TestCase):
    def published(self):
        trip=self.ready_trip(rests=());trip.refresh_from_db()
        result,_=services.publish_route(user=self.alice,trip=trip,expected_revision=trip.revision,
            request_key='consistency-publish',title='初始公开标题',summary='',confirmed_fields=['fields','review'])
        return trip,PublicRoute.objects.get(pk=result['route_id'])

    def test_condition_changed_during_review_cannot_update_public_plan(self):
        trip,route=self.published();other=Client();other.force_login(self.alice)
        calculate=services.run_calculation
        def change_conditions_after_calculation(*args,**kwargs):
            outcome=calculate(*args,**kwargs)
            fresh=Trip.objects.get(pk=trip.pk)
            response=confirm(other,fresh,budget='60.00',rests=())
            self.assertEqual(response.status_code,302)
            return outcome
        with patch.object(services,'run_calculation',side_effect=change_conditions_after_calculation):
            with self.assertRaises(DomainError):
                services.update_public_route(user=self.alice,route=route,expected_revision=route.revision,
                    request_key='race-plan-update',title='不应更新',confirmed_fields=['plan','fields','review'])
        route.refresh_from_db();self.assertEqual(route.versions.count(),1);self.assertEqual(route.title,'初始公开标题')

    def test_public_historical_version_cannot_be_overwritten(self):
        trip,route=self.published();version=route.latest_version
        version.projection={**version.projection,'title':'不应原地改写'}
        with self.assertRaises(ValidationError):version.save()
        version.refresh_from_db();self.assertEqual(version.projection['title'],'初始公开标题')

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(ConsistencyTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_public_consistency.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
