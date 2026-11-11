import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from aiadapter.config import AiConfig, ConfigError, PriceTable, load_config


PRICE_FIELDS = ('input_micros_per_million', 'cached_input_micros_per_million', 'output_micros_per_million')
ZERO_PRICE = dict(version='free', source_date='2026-12-02', **dict.fromkeys(PRICE_FIELDS, 0))


class PriceValidationTests(SimpleTestCase):
    def test_each_price_requires_a_nonnegative_integer(self):
        for field in ('input_micros_per_million', 'cached_input_micros_per_million', 'output_micros_per_million'):
            for value in (-1, 1.5, True, '2'):
                with self.subTest(field=field, value=value), self.assertRaises(ConfigError):
                    PriceTable(version='test', source_date='2026-12-02', **{field: value})

    def test_server_price_rejects_mixed_positive_negative_prices(self):
        for field in ('input_micros_per_million', 'cached_input_micros_per_million', 'output_micros_per_million'):
            prices = dict(version='test', source_date='2026-12-02', input_micros_per_million=1,
                          cached_input_micros_per_million=0, output_micros_per_million=1)
            prices[field] = -100
            with self.subTest(field=field), patch.dict(os.environ, {'DEEPSEEK_PRICE_JSON': json.dumps(prices)}):
                cfg = load_config()
                self.assertFalse(cfg.price_table.configured)
                self.assertFalse(cfg.live_available)

    def test_documented_zero_price_is_configured(self):
        table = PriceTable(**ZERO_PRICE)
        self.assertTrue(table.configured)
        self.assertEqual(table.estimate_micros(prompt_tokens=100, cached_tokens=20, completion_tokens=50), 0)
        self.assertFalse(PriceTable().configured)

    def test_missing_null_or_invalid_price_metadata_never_enables_live_calls(self):
        cases = [None, {}, {'version': None, 'source_date': None},
                 {'version': 'free', 'source_date': '2026-12-02'}]
        for name in ('version', 'source_date', *PRICE_FIELDS):
            missing = dict(ZERO_PRICE)
            missing.pop(name)
            cases.append(missing)
            cases.append({**ZERO_PRICE, name: None})
        for name in ('version', 'source_date'):
            for value in ('', '   ', False, 123):
                cases.append({**ZERO_PRICE, name: value})
        cases.append({**ZERO_PRICE, 'source_date': 'not-a-date'})
        for raw in cases:
            for source in ('environment', 'file'):
                with self.subTest(price=raw, source=source), tempfile.TemporaryDirectory() as root:
                    path = Path(root) / 'config.json'
                    payload = {'api_key': 'fake-key'}
                    if source == 'file':
                        payload['price'] = raw
                    path.write_text(json.dumps(payload), encoding='utf-8')
                    env = {'DEEPSEEK_CONFIG_PATH': str(path), 'DEEPSEEK_API_KEY': 'fake-key',
                           'DEEPSEEK_PRICE_JSON': json.dumps(raw) if source == 'environment' else ''}
                    with patch.dict(os.environ, env):
                        cfg = load_config()
                    self.assertTrue(cfg.has_key)
                    self.assertFalse(cfg.price_table.configured)
                    self.assertFalse(cfg.live_available)
                    if isinstance(raw, dict):
                        for name in ('version', 'source_date'):
                            if name in raw and raw[name] is None:
                                self.assertIsNone(getattr(cfg.price_table, name))

    def test_direct_table_requires_every_explicit_price_and_valid_metadata(self):
        for name in ('version', 'source_date', *PRICE_FIELDS):
            for omit in (True, False):
                values = dict(ZERO_PRICE)
                if omit:
                    values.pop(name)
                else:
                    values[name] = None
                with self.subTest(name=name, omit=omit):
                    table = PriceTable(**values)
                    self.assertFalse(table.configured)
                    self.assertFalse(AiConfig(api_key='fake-key', price_table=table).live_available)
                    with self.assertRaises(ConfigError):
                        table.estimate_micros(prompt_tokens=100, cached_tokens=0, completion_tokens=100)

    def test_explicit_server_zero_price_is_available_and_costs_zero(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            'DEEPSEEK_CONFIG_PATH': str(Path(root) / 'missing.json'),
            'DEEPSEEK_API_KEY': 'fake-key', 'DEEPSEEK_PRICE_JSON': json.dumps(ZERO_PRICE),
        }):
            cfg = load_config()
        self.assertTrue(cfg.live_available)
        self.assertEqual(cfg.price_table.estimate_micros(prompt_tokens=100, cached_tokens=20, completion_tokens=50), 0)
