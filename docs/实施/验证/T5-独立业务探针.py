"""编排侧边界回归；临时库，屏蔽真实模型及地图配置。"""
import os, sys, unittest
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH']=str(ROOT/'review-NO-REAL-AMAP.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.conf import settings
from django.test.runner import DiscoverRunner
from django.urls import reverse
from catalog.models import Place,PlaceVersion
from planning.testutils import T2TestCase
from planning.models import GenerationRequest
from planning import stats_services
from sharing import services
from sharing.models import PublicRoute

class BoundaryTests(T2TestCase):
    def publish(self,trip,fields=('fields','review')):
        trip.refresh_from_db()
        return services.publish_route(user=self.alice,trip=trip,expected_revision=trip.revision,
            request_key='independent-pub',title='原公开标题',summary='原介绍',confirmed_fields=list(fields))

    def test_publish_requires_server_confirmation(self):
        trip=self.ready_trip(rests=())
        with self.assertRaises(Exception):self.publish(trip,fields=())
        self.assertFalse(PublicRoute.objects.filter(source_trip=trip).exists())

    def test_metadata_update_is_visible_publicly(self):
        trip=self.ready_trip(rests=());result,_=self.publish(trip)
        route=PublicRoute.objects.get(pk=result['route_id'])
        services.update_public_route(user=self.alice,route=route,expected_revision=route.revision,
            request_key='independent-title',title='独立探针新标题',summary='独立探针新介绍')
        response=self.client.get(reverse('sharing:public_detail',args=[route.pk]))
        self.assertContains(response,'独立探针新标题');self.assertContains(response,'独立探针新介绍')

    def test_stale_place_version_cannot_publish(self):
        trip=self.ready_trip(rests=());place=Place.objects.get(code='SYN-A');version=place.latest_version()
        values={f.name:getattr(version,f.name) for f in PlaceVersion._meta.fields
                if f.name not in {'id','created_at','version_no'}}
        values.update(version_no=version.version_no+1,ticket_cents=(version.ticket_cents or 0)+1)
        PlaceVersion.objects.create(**values)
        with self.assertRaises(Exception):self.publish(trip)

    def test_invalid_parameters_are_logged_once(self):
        trip=self.ready_trip(rests=())
        data={'request_key':'invalid-population','expected_revision':trip.revision,'population':'abc','seed':'7'}
        for _ in range(2):
            response=self.client.post(reverse('planning:ga_search',args=[trip.pk]),data)
            self.assertEqual(response.status_code,400)
        rows=GenerationRequest.objects.filter(trip=trip,request_key=data['request_key'])
        self.assertEqual(rows.count(),1);self.assertEqual(rows.get().status,'input_error')

    def test_untrusted_post_cannot_set_experiment_source(self):
        trip=self.ready_trip(rests=())
        response=self.client.post(reverse('planning:ga_search',args=[trip.pk]),
            {'request_key':'source-spoof','expected_revision':trip.revision,'source':'experiment',
             'seed':'7','population':'16','max_generations':'2','max_submissions':'60'})
        self.assertLess(response.status_code,500)
        row=GenerationRequest.objects.get(trip=trip,request_key='source-spoof')
        self.assertEqual(row.source,'manual')

    def test_incomplete_legacy_cannot_improve_formal_rate(self):
        trip=self.ready_trip(rests=())
        GenerationRequest.objects.create(owner=self.alice,trip=trip,request_key='daily',
            source='manual',status='input_error',intent_digest='a'*64)
        GenerationRequest.objects.create(owner=self.alice,trip=trip,request_key='historic',source='legacy',status='passed')
        summary=stats_services.summarise(GenerationRequest.objects.filter(trip=trip))
        self.assertIn(summary['pass_rate'],(None,0))

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*args,**kwargs):return unittest.defaultTestLoader.loadTestsFromTestCase(BoundaryTests)
    settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t5_independent.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
