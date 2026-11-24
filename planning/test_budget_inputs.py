"""Budget validation through the normal condition-confirmation endpoint."""

from .models import ConditionVersion
from .testutils import T2TestCase, confirm


class BudgetInputTests(T2TestCase):
    def test_invalid_budget_returns_field_error_without_writing_conditions(self):
        trip = self.ready_trip(order="SYN-A")
        condition_id, revision = trip.current_condition_id, trip.revision
        count = ConditionVersion.objects.filter(trip=trip).count()
        for value in ("NaN", "sNaN", "Infinity", "-Infinity", "1e999", "9" * 40, "0.001", "-0.01"):
            with self.subTest(value=value):
                response = confirm(self.client, trip, budget=value)
                self.assertEqual(response.status_code, 400)
                trip.refresh_from_db()
                self.assertEqual((trip.current_condition_id, trip.revision), (condition_id, revision))
                self.assertEqual(ConditionVersion.objects.filter(trip=trip).count(), count)

    def test_valid_budget_preserves_exact_cents(self):
        trip = self.ready_trip(order="SYN-A")
        for value, cents in (("0", 0), ("0.01", 1), ("200.50", 20050), ("1e2", 10000)):
            with self.subTest(value=value):
                response = confirm(self.client, trip, budget=value)
                self.assertEqual(response.status_code, 302)
                trip.refresh_from_db()
                self.assertEqual(trip.current_condition.budget_cents, cents)
