"""重复请求追加审计，不能用旧detail覆盖归属者刚提交的原响应。"""
import importlib.util,unittest,threading
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('t5_bootstrap',Path(__file__).with_name('T5-独立业务探针.py'))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)
from django.conf import settings
from django.test import TransactionTestCase
from django.test.runner import DiscoverRunner
from django.db import close_old_connections
from django.db.models.query import QuerySet
from django.contrib.auth.models import User
from planning.models import GenerationRequest,Trip
from planning import request_log

class AuditConcurrencyTests(TransactionTestCase):
    def test_concurrent_audit_keeps_committed_original_response(self):
        owner=User.objects.create_user('qa_audit_owner',password='test-only-audit')
        trip=Trip.objects.create(owner=owner,name='隔离审计并发',trip_date='2026-10-27')
        record=GenerationRequest.objects.create(owner=owner,trip=trip,request_key='audit-race',status='processing')
        audit_read=threading.Event();primary_done=threading.Event();local=threading.local();errors=[]
        original_first=QuerySet.first
        def controlled_first(query):
            result=original_first(query)
            if query.model is GenerationRequest and result and result.pk==record.pk and threading.current_thread().name=='qa-audit':
                local.reads=getattr(local,'reads',0)+1
                if local.reads==2:
                    audit_read.set()
                    if not primary_done.wait(8):raise AssertionError('主请求未完成')
            return result
        def audit_worker():
            close_old_connections()
            try:request_log.finish(GenerationRequest.objects.get(pk=record.pk),outcome='input_error',owned=False)
            except Exception as exc:errors.append(type(exc).__name__+': '+str(exc))
            finally:close_old_connections()
        with patch.object(QuerySet,'first',new=controlled_first):
            thread=threading.Thread(target=audit_worker,name='qa-audit');thread.start()
            try:
                self.assertTrue(audit_read.wait(8),'没有进入预期的审计读写交错')
                request_log.finish(record,outcome='passed',response={'ok':True,'status':'succeeded','run_id':42,'preview_id':43},detail={'degraded':True})
            finally:primary_done.set()
            thread.join(timeout=12)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
        record.refresh_from_db();self.assertEqual(record.status,'passed')
        self.assertEqual(record.detail.get('response',{}).get('run_id'),42,'追加审计覆盖了刚提交的原响应')
        self.assertTrue(record.detail.get('degraded'),'追加审计覆盖了原退化标记')

    def test_primary_commit_keeps_audit_written_after_initial_read(self):
        owner=User.objects.create_user('qa_audit_reverse',password='test-only-audit')
        trip=Trip.objects.create(owner=owner,name='隔离反向交错',trip_date='2026-10-27')
        record=GenerationRequest.objects.create(owner=owner,trip=trip,request_key='audit-reverse',status='processing')
        primary_read=threading.Event();audit_done=threading.Event();local=threading.local();errors=[]
        original_first=QuerySet.first
        def controlled_first(query):
            result=original_first(query)
            if query.model is GenerationRequest and result and result.pk==record.pk and threading.current_thread().name=='qa-primary':
                local.reads=getattr(local,'reads',0)+1
                if local.reads==1:
                    primary_read.set()
                    if not audit_done.wait(8):raise AssertionError('审计请求未完成')
            return result
        def primary_worker():
            close_old_connections()
            try:request_log.finish(GenerationRequest.objects.get(pk=record.pk),outcome='passed',response={'ok':True,'status':'succeeded','run_id':42,'preview_id':43})
            except Exception as exc:errors.append(type(exc).__name__+': '+str(exc))
            finally:close_old_connections()
        with patch.object(QuerySet,'first',new=controlled_first):
            thread=threading.Thread(target=primary_worker,name='qa-primary');thread.start()
            try:
                self.assertTrue(primary_read.wait(8),'没有进入归属者读写交错')
                request_log.finish(record,outcome='input_error',owned=False)
            finally:audit_done.set()
            thread.join(timeout=12)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
        record.refresh_from_db();self.assertEqual(record.status,'passed')
        self.assertEqual(record.detail.get('response',{}).get('run_id'),42)
        self.assertTrue(record.detail.get('concurrent_attempts'),'主请求提交覆盖了已经成功追加的审计')

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(AuditConcurrencyTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_audit_race.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
