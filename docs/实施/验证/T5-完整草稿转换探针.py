"""剩余方案另存完整草稿时不能沿用执行行程与旧确认条件。"""
import importlib.util,unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('t5_bootstrap',Path(__file__).with_name('T5-独立业务探针.py'))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.conf import settings
from django.test.runner import DiscoverRunner
from planning.testutils import T2TestCase
from planning.models import Trip,PlanMode
from planning import services as planning_services
from sharing import services

class FullDraftTests(T2TestCase):
    def test_remaining_becomes_independent_unconfirmed_full_draft(self):
        source=self.adopted_started_trip(rests=());source.refresh_from_db()
        planning_services.save_draft_order(trip=source,expected_revision=source.revision,
            order=['SYN-A','SYN-B'],mode=PlanMode.REMAINING)
        source.refresh_from_db();before_revision=source.revision;before_plans=source.plans.count()
        result,_=services.save_remaining_as_draft(user=self.alice,trip=source,
            expected_revision=source.revision,request_key='new-full-draft',confirmed_fields=['conditions'])
        copied=Trip.objects.get(pk=result['trip_id'])
        self.assertNotEqual(copied.pk,source.pk,'另存不能仍指向执行中的源行程，否则不能独立改日期与起点')
        self.assertEqual(copied.status,'not_started');self.assertIsNone(copied.current_condition_id)
        self.assertIsNone(copied.adopted_plan_id);self.assertFalse(copied.visits.exists())
        self.assertEqual(list(copied.reference_order),['SYN-A','SYN-B'])
        source.refresh_from_db();self.assertEqual(source.status,'in_progress')
        self.assertEqual(source.revision,before_revision);self.assertEqual(source.plans.count(),before_plans)

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(FullDraftTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_full_draft.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
