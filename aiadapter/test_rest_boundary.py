from django.test import SimpleTestCase

from aiadapter.errors import AiSchemaError
from aiadapter.schema import parse_condition_patch
from tests.fixtures import initial_request
from tripcalc import Interval, calculate, codes


class RestBoundaryTests(SimpleTestCase):
    def test_midnight_end_is_accepted_by_adapter_and_core(self):
        result = parse_condition_patch({'patch': {'rest_intervals': [[86399, 86400]]}}, allowed_ids=set())
        self.assertEqual(result.patch['rest_intervals'], [[86399, 86400]])
        request = initial_request(rests=tuple(Interval(*row) for row in result.patch['rest_intervals']))
        errors = calculate(request).errors
        self.assertNotIn(codes.E_SOD_OUT_OF_RANGE, [error.code for error in errors])
        self.assertNotIn(codes.E_REST_INTERVAL_INVALID, [error.code for error in errors])

    def test_out_of_day_or_empty_rest_is_rejected_by_both_layers(self):
        for start, end in ((86400, 86401), (86399, 86401), (86400, 86400), (-1, 1), (86399, 86399)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(AiSchemaError):
                    parse_condition_patch({'patch': {'rest_intervals': [[start, end]]}}, allowed_ids=set())
                errors = calculate(initial_request(rests=(Interval(start, end),))).errors
                self.assertTrue({codes.E_SOD_OUT_OF_RANGE, codes.E_REST_INTERVAL_INVALID} & {e.code for e in errors})
