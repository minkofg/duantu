"""隔离库：仅剩运行快照或公开历史时，精确版本仍不能删除。"""
import importlib.util,sys,unittest
from pathlib import Path
base=Path(__file__).with_name('T5-独立业务探针.py')
spec=importlib.util.spec_from_file_location('t5_review_bootstrap',base)
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.core.exceptions import ValidationError
from django.conf import settings
from django.test.runner import DiscoverRunner
from catalog.models import Place,TransportLeg
from planning.models import SearchRun,GenerationRequest
from planning import request_log
from planning.errors import IdempotencyConflict
from planning.testutils import T2TestCase
from sharing.models import PublicRoute,PublicRouteVersion

class ReferenceTests(T2TestCase):
    def version_and_leg(self):
        version=Place.objects.get(code='SYN-A').latest_version()
        leg=TransportLeg.objects.filter(from_place__code='SYN-O0',to_place__code='SYN-A').latest('pk')
        return version,leg

    def test_search_only_protects_exact_versions_and_legs(self):
        trip=self.create_trip();version,leg=self.version_and_leg()
        SearchRun.objects.create(owner=self.alice,trip=trip,request_key='only-snapshot',
            used_versions={'SYN-A':version.pk},used_legs={'SYN-O0->SYN-A':leg.pk})
        for obj in (version,leg):
            with self.subTest(kind=type(obj).__name__):
                with self.assertRaises(ValidationError):obj.delete()

    def test_public_history_without_private_source_protects_versions(self):
        version,leg=self.version_and_leg()
        route=PublicRoute.objects.create(owner=self.alice,title='历史独立副本',status='withdrawn')
        PublicRouteVersion.objects.create(public_route=route,version_no=1,
            projection={'stops':[{'code':'SYN-A','version_no':version.version_no}]},
            basis={'used_versions':{'SYN-A':version.pk},'used_legs':{'SYN-O0->SYN-A':leg.pk}})
        for obj in (version,leg):
            with self.subTest(kind=type(obj).__name__):
                with self.assertRaises(ValidationError):obj.delete()

    def test_unknown_intent_is_not_treated_as_same_request(self):
        trip=self.create_trip()
        row=GenerationRequest.objects.create(owner=self.alice,trip=trip,request_key='empty-old-digest',
            intent_digest='',status='passed',source='legacy')
        with self.assertRaises(IdempotencyConflict):
            request_log.start(owner=self.alice,trip=trip,mode='initial',source='manual',
                request_key=row.request_key,intent={'population':99})
        row.refresh_from_db();self.assertEqual(row.status,'passed');self.assertEqual(row.intent_digest,'')

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*args,**kwargs):return unittest.defaultTestLoader.loadTestsFromTestCase(ReferenceTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_reference.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
