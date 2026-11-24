import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from aiadapter.config import ConfigError, PriceTable
from planning import ai_budget, ai_services
from planning.ai_budget import Reservation, estimate_reservation, reserve, settle
from planning.errors import InvalidInput
from planning.models import AiBudget, AiLedger


class BudgetPriceRegressionTests(TestCase):
    def test_mixed_prices_are_rejected_before_successful_reservation(self):
        budget = AiBudget.current()
        for field in ('input_micros_per_million', 'cached_input_micros_per_million', 'output_micros_per_million'):
            with self.subTest(field=field):
                prices = dict(input_micros_per_million=1, cached_input_micros_per_million=0,
                              output_micros_per_million=1)
                prices[field] = -100
                with self.assertRaises(ConfigError):
                    table = PriceTable(version='bad', source_date='2026-12-02', **prices)
                    reservation = estimate_reservation(budget=budget, input_token_upper_bound=100,
                                                       max_output_tokens=100, price=table)
                    reserve(reservation)
                self.assertFalse(AiLedger.objects.exists())
                budget.refresh_from_db()
                self.assertEqual(budget.reserved_micros, 0)

    def test_negative_reservation_is_rejected_instead_of_marked_successful(self):
        reservation = Reservation(micros=-1, input_tokens=1, output_tokens=1)
        with self.assertRaises(InvalidInput):
            reserve(reservation)
        self.assertFalse(reservation.reserved)
        self.assertFalse(AiLedger.objects.exists())

    def test_zero_cost_reservation_has_a_settleable_ledger(self):
        reservation = estimate_reservation(budget=AiBudget.current(), input_token_upper_bound=100,
                                           max_output_tokens=100,
                                           price=PriceTable(version='free', source_date='2026-12-02',
                                                            input_micros_per_million=0,
                                                            cached_input_micros_per_million=0,
                                                            output_micros_per_million=0))
        self.assertTrue(reserve(reservation))
        ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
        self.assertEqual(ledger.reserved_micros, 0)
        self.assertTrue(settle(reservation=reservation, actual_micros=0)['settled'])

    def test_missing_or_null_price_snapshot_cannot_reserve_zero_cost(self):
        cases = [{}, {'version': None, 'source_date': None},
                 {'version': 'free', 'source_date': '2026-12-02'}]
        for price in cases:
            with self.subTest(price=price):
                reservation = Reservation(micros=0, input_tokens=100, output_tokens=100, price=price)
                with self.assertRaises(InvalidInput):
                    reserve(reservation)
                self.assertFalse(reservation.reserved)
                self.assertFalse(AiLedger.objects.exists())


class DatabasePriceConfigurationTests(TestCase):
    ZERO = dict(price_version='free', price_source_date='2026-12-02', input_micros_per_million=0,
                cached_input_micros_per_million=0, output_micros_per_million=0)
    FIELDS = ('input_micros_per_million', 'cached_input_micros_per_million', 'output_micros_per_million')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='duantu-price-tests-')
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'fake-key', 'DEEPSEEK_PRICE_JSON': '',
                                     'DEEPSEEK_CONFIG_PATH': str(Path(tmp.name) / 'missing.json')})
        env.start()
        self.addCleanup(env.stop)

    def test_explicit_database_zero_price_is_merged_reserved_and_settled(self):
        budget = AiBudget.objects.create(pk=1, **self.ZERO)
        budget.refresh_from_db()
        self.assertTrue(budget.price_configured)
        cfg = ai_services.ai_config()
        self.assertTrue(cfg.price_table.configured)
        self.assertTrue(cfg.live_available)
        with patch.dict(os.environ, {'DEEPSEEK_PRICE_JSON': json.dumps({
            'version': 'free', 'source_date': '2026-12-02', **dict.fromkeys(self.FIELDS, 0),
        })}):
            self.assertEqual(ai_services.ai_config().price_table.as_dict(), cfg.price_table.as_dict())
        reservation = estimate_reservation(budget=budget, input_token_upper_bound=100, max_output_tokens=100,
                                           price=cfg.price_table)
        self.assertEqual(reservation.micros, 0)
        self.assertTrue(reserve(reservation))
        self.assertEqual(AiLedger.objects.get(call_uid=reservation.call_uid).reserved_micros, 0)
        self.assertTrue(settle(reservation=reservation, actual_micros=0)['settled'])

    def test_missing_database_prices_are_not_implicitly_free(self):
        for name in (None, *self.FIELDS):
            values = dict(self.ZERO)
            if name is None:
                for field in self.FIELDS:
                    values.pop(field)
            else:
                values.pop(name)
            with self.subTest(missing=name):
                AiBudget.objects.all().delete()
                budget = AiBudget.objects.create(pk=1, **values)
                budget.refresh_from_db()
                self.assertFalse(budget.price_configured)
                self.assertFalse(ai_services.ai_config().live_available)
                with self.assertRaises(InvalidInput):
                    estimate_reservation(budget=budget, input_token_upper_bound=100, max_output_tokens=100)
                self.assertFalse(AiLedger.objects.exists())

    def test_invalid_database_prices_disable_model_and_service(self):
        cases = [{}]
        for field in self.FIELDS:
            for value in (None, -1):
                cases.append({**self.ZERO, field: value})
        for field in ('price_version', 'price_source_date'):
            for value in ('', '   '):
                cases.append({**self.ZERO, field: value})
        cases.append({**self.ZERO, 'price_source_date': 'not-a-date'})
        for values in cases:
            with self.subTest(values=values):
                AiBudget.objects.all().delete()
                budget = AiBudget.objects.create(pk=1, **values)
                budget.refresh_from_db()
                self.assertFalse(budget.price_configured)
                self.assertFalse(ai_services.ai_config().price_table.configured)
                self.assertFalse(ai_services.ai_config().live_available)
                self.assertFalse(ai_services.ai_status()['live_available'])
                self.assertFalse(AiLedger.objects.exists())

    def test_null_and_nontext_metadata_are_invalid_before_database_writes(self):
        for field in ('price_version', 'price_source_date'):
            for value in (None, False, 123):
                budget = AiBudget(**{**self.ZERO, field: value})
                with self.subTest(field=field, value=value), patch.object(AiBudget, 'current', return_value=budget):
                    self.assertFalse(budget.price_configured)
                    self.assertFalse(ai_services.ai_config().live_available)


class ExplicitPriceMigrationTests(TransactionTestCase):
    def test_migration_disables_ambiguous_legacy_zero_prices_and_preserves_accounting(self):
        old = [('planning', '0011_trip_day_destination_multidayplan_trip_multiday')]
        new = [('planning', '0012_aibudget_explicit_prices')]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(old)
            apps = executor.loader.project_state(old).apps
            budget_model = apps.get_model('planning', 'AiBudget')
            ledger_model = apps.get_model('planning', 'AiLedger')
            budget_model.objects.create(pk=1, price_version='ambiguous', price_source_date='2026-12-02',
                                        spent_micros=123, reserved_micros=456)
            budget_model.objects.create(pk=2, price_version='paid', price_source_date='2026-12-02',
                                        input_micros_per_million=1, cached_input_micros_per_million=0,
                                        output_micros_per_million=2)
            ledger_model.objects.create(call_uid='historic-price', reserved_micros=456,
                                        input_micros_per_million=0, cached_input_micros_per_million=0,
                                        output_micros_per_million=0)
            MigrationExecutor(connection).migrate(new)
            legacy = AiBudget.objects.get(pk=1)
            self.assertFalse(legacy.price_configured)
            self.assertIsNone(legacy.input_micros_per_million)
            self.assertIsNone(legacy.cached_input_micros_per_million)
            self.assertIsNone(legacy.output_micros_per_million)
            self.assertEqual((legacy.spent_micros, legacy.reserved_micros), (123, 456))
            self.assertTrue(AiBudget.objects.get(pk=2).price_configured)
            self.assertEqual(AiLedger.objects.get(call_uid='historic-price').reserved_micros, 456)
            self.assertEqual(AiLedger.objects.get(call_uid='historic-price').input_micros_per_million, 0)
        finally:
            MigrationExecutor(connection).migrate(new)
