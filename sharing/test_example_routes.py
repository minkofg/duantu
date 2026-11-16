from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from planning.models import Trip
from planning.test_realdata_business_v8 import V8ImportedCatalogMixin
from sharing.models import PublicRoute


class ExampleRouteTests(V8ImportedCatalogMixin, TestCase):
    def test_seeded_routes_stay_visible_and_can_be_copied(self):
        call_command("seed_example_routes", stdout=StringIO())
        examples = PublicRoute.objects.exclude(sample_key=None).order_by("pk")
        route_ids = list(examples.values_list("pk", flat=True))
        self.assertEqual(len(route_ids), 3)
        call_command("seed_example_routes", stdout=StringIO())
        self.assertEqual(list(examples.values_list("pk", flat=True)), route_ids)

        listing = Client().get(reverse("sharing:public_list"))
        self.assertEqual(listing.status_code, 200)
        samples = listing.context["route_groups"][0]
        self.assertEqual(samples["title"], "系统示例")
        self.assertEqual([row["id"] for row in samples["routes"]], route_ids)
        example = examples.first()
        self.assertTrue(example.latest_version.basis["formally_passed"])
        self.assertContains(
            Client().get(reverse("sharing:public_detail", args=[example.pk])),
            "系统示例",
        )
        response = self.client.post(reverse("sharing:copy_route", args=[example.pk]), {"request_key": "copy-example"})
        self.assertEqual(response.status_code, 302)
        copy = Trip.objects.get(owner=self.user)
        self.assertEqual(copy.reference_order, [stop["code"] for stop in example.latest_version.projection["stops"]])
        self.assertIsNone(copy.current_condition_id)
        self.assertRedirects(response, reverse("planning:guided_edit", args=[copy.pk]))
