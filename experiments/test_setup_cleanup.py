from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from experiments import tests_formal_pipeline


class FormalSetupCleanupTests(TransactionTestCase):
    def test_failed_class_setup_rolls_back_transactions_and_removes_temp_directory(self):
        class FailingPipeline(tests_formal_pipeline.FormalV10PipelineTests):
            pass

        before = tuple(connection.atomic_blocks)
        roots = []

        def fail(preparation, **kwargs):
            roots.append(Path(preparation).parent)
            raise FileNotFoundError('injected missing offline source')

        # 在断言失败时也恢复测试连接，避免回归测试本身污染后续测试。
        try:
            with patch('experiments.realdata_taskprep.write_preparation_package', side_effect=fail):
                with self.assertRaisesRegex(FileNotFoundError, 'injected'):
                    FailingPipeline.setUpClass()
            # unittest 在 setUpClass 失败后仍执行注册的类级清理。
            FailingPipeline.doClassCleanups()
            self.assertEqual(tuple(connection.atomic_blocks), before)
            self.assertTrue(roots)
            self.assertFalse(roots[0].exists())
        finally:
            if len(connection.atomic_blocks) > len(before):
                FailingPipeline.tearDownClass()
            FailingPipeline.doClassCleanups()
