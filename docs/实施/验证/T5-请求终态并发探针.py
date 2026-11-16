"""真实SQLite独立连接：先完成的终态不能被读到旧processing的并发回调覆盖。"""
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

class TerminalConcurrencyTests(TransactionTestCase):
    def test_stale_processing_read_cannot_overwrite_committed_terminal(self):
        owner=User.objects.create_user('isolated_race_owner',password='test-only-race-password')
        trip=Trip.objects.create(owner=owner,name='隔离并发探针',trip_date='2026-10-27')
        row=GenerationRequest.objects.create(owner=owner,trip=trip,request_key='concurrent-finish',status='processing')
        reads=threading.Barrier(2);success_written=threading.Event();errors=[];original_first=QuerySet.first
        def synchronised_first(query):
            result=original_first(query)
            if query.model is GenerationRequest and result and result.pk==row.pk and result.status=='processing':
                reads.wait(timeout=8)
                if threading.current_thread().name=='qa-stale-failure':
                    if not success_written.wait(8):raise AssertionError('第一终态未完成')
            return result
        def worker(outcome):
            close_old_connections()
            try:
                current=GenerationRequest.objects.get(pk=row.pk)
                request_log.finish(current,outcome=outcome,error_code='' if outcome=='passed' else 'QA_SECOND_FINISH')
            except Exception as exc:errors.append(type(exc).__name__+': '+str(exc))
            finally:
                if outcome=='passed':success_written.set()
                close_old_connections()
        with patch.object(QuerySet,'first',new=synchronised_first):
            threads=[threading.Thread(target=worker,args=('passed',),name='qa-primary-success'),
                     threading.Thread(target=worker,args=('input_error',),name='qa-stale-failure')]
            for thread in threads:thread.start()
            for thread in threads:thread.join(timeout=15)
        self.assertFalse(any(t.is_alive() for t in threads));self.assertEqual(errors,[])
        row.refresh_from_db();self.assertEqual(row.status,'passed','并发回调以旧processing判断覆盖了已完成成功')

if __name__=='__main__':
    class Runner(DiscoverRunner):
        def build_suite(self,*a,**k):return unittest.defaultTestLoader.loadTestsFromTestCase(TerminalConcurrencyTests)
    settings.DATABASES['default']['TEST']['NAME']=boot.ROOT/'review_t5_terminal_race.sqlite3'
    raise SystemExit(bool(Runner(verbosity=2,interactive=False).run_tests([])))
