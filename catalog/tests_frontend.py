from django.test import TestCase
from catalog.models import Place

class PublicCatalogSelectionTests(TestCase):
    def setUp(self):
        Place.objects.create(code="REAL-UI", name="真实景点", kind="attraction", is_synthetic=False)
        Place.objects.create(code="DEMO-UI", name="测试景点", kind="attraction", is_synthetic=True)
    def test_default_browsing_excludes_demo_and_explicit_demo_is_separate(self):
        response = self.client.get("/catalog/")
        self.assertEqual([r["place"].code for r in response.context["rows"]], ["REAL-UI"])
        response = self.client.get("/catalog/?source=demo")
        self.assertEqual([r["place"].code for r in response.context["rows"]], ["DEMO-UI"])
    def test_search_does_not_bypass_selected_source(self):
        response = self.client.get("/catalog/", {"q": "测试景点"})
        self.assertEqual(response.context["rows"], [])
        response = self.client.get("/catalog/", {"q": "测试景点", "source": "demo"})
        self.assertEqual(len(response.context["rows"]), 1)
