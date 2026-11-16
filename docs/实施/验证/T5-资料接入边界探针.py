"""隔离库：闭馆/起点阻断、dry-run无写入、合成与真实交通隔离。"""
import importlib.util,unittest,json,io,tempfile
from pathlib import Path
spec=importlib.util.spec_from_file_location('t5_bootstrap',Path(__file__).with_name('T5-独立业务探针.py'))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.conf import settings
from django.test.runner import DiscoverRunner
from django.core.management import call_command,CommandError
from django.urls import reverse
from planning.testutils import T2TestCase
from planning.models import SearchRun
from planning import calc_adapter
from catalog.models import Place,PlaceVersion,CatalogDataset,TransportLeg,CatalogState

class DataBoundaryTests(T2TestCase):
    def test_closed_must_visit_cannot_create_green_ga_preview(self):
        trip=self.ready_trip(rests=());place=Place.objects.get(code='SYN-A');v=place.latest_version()
        fields={f.name:getattr(v,f.name) for f in PlaceVersion._meta.fields if f.name not in {'id','created_at','version_no'}}
        fields.update(version_no=v.version_no+1,closure_rules={'closed_dates':[str(trip.trip_date)]})
        PlaceVersion.objects.create(**fields);self.confirm(trip,rests=());trip.refresh_from_db()
        result,_,extra=calc_adapter.run_calculation(trip=trip,condition=trip.current_condition,order=['SYN-A','SYN-B'],mode='initial')
        self.assertFalse(calc_adapter.result_to_dict(result,extra_conflicts=extra)['formally_passed'])
        self.client.post(reverse('planning:ga_search',args=[trip.pk]),{'expected_revision':trip.revision,
            'request_key':'closed-must-visit','seed':'7','population':'16','max_generations':'2','max_submissions':'60'})
        run=SearchRun.objects.get(trip=trip,request_key='closed-must-visit')
        if run.preview_id:self.assertFalse(run.preview.result_snapshot.get('formally_passed'),'闭馆点生成绿色GA预览')

    def test_unplannable_origin_is_checked_by_manual_calculation(self):
        trip=self.ready_trip(rests=());origin=Place.objects.get(code='SYN-O0')
        origin.planning_allowed=False;origin.save(update_fields=['planning_allowed']);trip.refresh_from_db()
        result,_,extra=calc_adapter.run_calculation(trip=trip,condition=trip.current_condition,order=['SYN-A','SYN-B'],mode='initial')
        self.assertFalse(calc_adapter.result_to_dict(result,extra_conflicts=extra)['formally_passed'],'不可规划起点被忽略')

    def signature(self):
        return (CatalogDataset.objects.count(),Place.objects.count(),PlaceVersion.objects.count(),TransportLeg.objects.count(),CatalogState.current())

    def test_real_catalog_dry_run_has_no_database_writes(self):
        before=self.signature();call_command('import_real_catalog',stdout=io.StringIO(),verbosity=0)
        self.assertEqual(self.signature(),before)

    def test_transport_dry_run_has_no_database_writes(self):
        before=self.signature();call_command('import_transport_legs',stdout=io.StringIO(),verbosity=0)
        self.assertEqual(self.signature(),before)

    def test_synthetic_transport_cannot_be_attached_to_real_nodes(self):
        dataset=CatalogDataset.objects.create(key='REAL-ISOLATED-QA',title='隔离测试真实分类',is_synthetic=False)
        for code in ['REAL-QA-A','REAL-QA-B']:
            Place.objects.create(code=code,name=code,dataset=dataset,is_synthetic=False,is_enabled=False,planning_allowed=False)
        data=json.loads((boot.ROOT/'data/transport/legs-fixture-synthetic.json').read_text(encoding='utf8'))
        data['dataset_id']=dataset.key;data['legs']=[dict(data['legs'][0],**{'from':'REAL-QA-A','to':'REAL-QA-B'})]
        before=self.signature()
        with tempfile.TemporaryDirectory(prefix='t5-import-qa-') as temp:
            path=Path(temp)/'fixture.json';path.write_text(json.dumps(data),encoding='utf8')
            with self.assertRaises(CommandError):call_command('import_transport_legs',path=str(path),apply=True,stdout=io.StringIO(),verbosity=0)
        self.assertEqual(self.signature(),before)

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(DataBoundaryTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_data_boundaries.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
