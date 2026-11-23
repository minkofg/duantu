from importlib import import_module
from pathlib import Path

from django.test import TestCase
from django.urls import reverse

from catalog.models import Place, VerificationStatus

ROOT = Path(__file__).resolve().parents[1]


class PublicCatalogSelectionTests(TestCase):
    def setUp(self):
        Place.objects.create(
            code="REAL-UI",
            name="真实景点",
            kind="attraction",
            address="湖南省长沙市岳麓区麓山路273号",
            is_synthetic=False,
        )
        Place.objects.create(code="DEMO-UI", name="测试景点", kind="attraction", is_synthetic=True)

    def test_browsing_excludes_synthetic_places_with_or_without_legacy_source(self):
        for url in ("/catalog/", "/catalog/?source=demo"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual([r["place"].code for r in response.context["rows"]], ["REAL-UI"])
                self.assertContains(response, 'action="/catalog/"')
                self.assertContains(response, 'class="catalog-reset" href="/catalog/"')
                self.assertContains(response, "travel/discover.css?v=2")
                self.assertNotContains(response, "示例景点")
                self.assertNotContains(response, "source=demo")
                self.assertNotContains(response, "source%3Ddemo")
                self.assertNotContains(response, 'name="source"')

    def test_legacy_source_does_not_make_synthetic_places_searchable(self):
        response = self.client.get("/catalog/", {"q": "测试景点", "source": "demo"})
        self.assertEqual(response.context["rows"], [])
        self.assertContains(response, '<a href="/catalog/">查看全部</a>')

    def test_place_list_search_matches_address(self):
        response = self.client.get("/catalog/", {"q": "麓山路273号"})
        self.assertEqual([r["place"].code for r in response.context["rows"]], ["REAL-UI"])


class HomeSuggestTests(TestCase):
    def setUp(self):
        self.suggest_url = reverse("catalog:place_suggest")
        # 真实可规划景点（含名称前缀、名称包含、地址匹配及超过 8 条上限测试）
        self.yuelu = Place.objects.create(
            code="CS-TEST-01",
            name="岳麓书院",
            kind="attraction",
            address="湖南省长沙市岳麓区麓山路273号",
            summary="千年学府",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        self.art = Place.objects.create(
            code="CS-TEST-02",
            name="湖南美术馆",
            kind="attraction",
            address="湖南省长沙市岳麓区靳江路2号",
            summary="公共美术馆",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        self.sub_name = Place.objects.create(
            code="CS-TEST-03",
            name="古镇岳麓印象",
            kind="attraction",
            address="湖南省长沙市望城区铜官街道",
            summary="文旅展示",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        # 再补 7 条均含“长沙”的真实景点以验证最多返回 8 条
        for idx in range(4, 12):
            Place.objects.create(
                code=f"CS-TEST-{idx:02d}",
                name=f"长沙景点{idx:02d}",
                kind="attraction",
                address=f"湖南省长沙市开福区测试路{idx}号",
                is_enabled=True,
                planning_allowed=True,
                is_synthetic=False,
                verification_status=VerificationStatus.VERIFIED,
            )

        # 应被隔离的节点：预设起点、停用景点、待核实/不可规划景点、合成演示景点
        Place.objects.create(
            code="CS-ORIGIN-01",
            name="长沙五一广场起点",
            kind="origin",
            address="湖南省长沙市岳麓区起点路1号",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        Place.objects.create(
            code="CS-DISABLED-01",
            name="停用长沙景点",
            kind="attraction",
            address="湖南省长沙市岳麓区停用路2号",
            is_enabled=False,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        Place.objects.create(
            code="CS-PENDING-01",
            name="待核实岳麓景点",
            kind="attraction",
            address="湖南省长沙市岳麓区待核实路3号",
            is_enabled=True,
            planning_allowed=False,
            is_synthetic=False,
            verification_status=VerificationStatus.PENDING,
        )
        Place.objects.create(
            code="SYN-TEST-01",
            name="合成岳麓演示点",
            kind="attraction",
            address="湖南省长沙市岳麓区合成路4号",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=True,
            verification_status=VerificationStatus.SYNTHETIC_FIXTURE,
        )
        Place.objects.create(
            code="SYN-ORIGIN-01",
            name="合成岳麓起点",
            kind="origin",
            address="湖南省长沙市岳麓区合成起点",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=True,
            verification_status=VerificationStatus.SYNTHETIC_FIXTURE,
        )

    def test_empty_query_returns_empty_items(self):
        response = self.client.get(self.suggest_url, {"q": "   "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"items": []})

    def test_suggest_prioritizes_name_prefix_and_matches_address_with_minimal_fields(self):
        response = self.client.get(self.suggest_url, {"q": "岳麓"})
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        codes = [item["code"] for item in items]
        self.assertEqual(codes, ["CS-TEST-01", "CS-TEST-03", "CS-TEST-02"])
        self.assertEqual(
            items[0],
            {
                "code": "CS-TEST-01",
                "name": "岳麓书院",
                "address": "湖南省长沙市岳麓区麓山路273号",
                "url": reverse("catalog:place_detail", args=["CS-TEST-01"]),
            },
        )
        self.assertEqual(set(items[0].keys()), {"code", "name", "address", "url"})

        by_addr = self.client.get(self.suggest_url, {"q": "靳江路"})
        self.assertEqual([item["code"] for item in by_addr.json()["items"]], ["CS-TEST-02"])

    def test_suggest_limits_to_eight_items_and_isolates_invalid_or_demo_places(self):
        response = self.client.get(self.suggest_url, {"q": "长沙"})
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual(len(items), 8)
        returned_codes = {item["code"] for item in items}
        self.assertTrue(returned_codes.isdisjoint({"CS-ORIGIN-01", "CS-DISABLED-01", "CS-PENDING-01", "SYN-TEST-01", "SYN-ORIGIN-01"}))

        demo_resp = self.client.get(self.suggest_url, {"q": "岳麓", "source": "demo"})
        self.assertEqual(demo_resp.status_code, 200)
        self.assertEqual([item["code"] for item in demo_resp.json()["items"]], ["CS-TEST-01", "CS-TEST-03", "CS-TEST-02"])

    def test_home_template_mounts_suggest_widget_without_breaking_form_submit(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf8")
        self.assertIn('class="home-search-field"', body)
        self.assertIn('id="home-query"', body)
        self.assertIn(f'data-suggest-url="{self.suggest_url}"', body)
        self.assertIn('id="home-suggest-list"', body)
        self.assertIn('role="listbox"', body)
        self.assertIn("travel/home.css?v=4", body)
        self.assertIn("travel/home_suggest.js?v=2", body)
        self.assertIn(f'action="{reverse("catalog:place_list")}"', body)

    def test_home_suggest_css_keeps_floating_vertical_layout_and_capsule_button(self):
        css = (ROOT / "static/travel/home.css").read_text(encoding="utf8")
        self.assertIn(".home-search-field {\n  position: relative;", css)
        self.assertIn("align-self: center;", css)
        self.assertIn("position: absolute;\n  top: calc(100% + 6px);", css)
        self.assertIn("z-index: 40;", css)
        self.assertIn("max-height: 280px;", css)
        self.assertIn("flex-direction: column;", css)
        self.assertIn("border-bottom: 1px solid #f1f5f9;", css)
        self.assertIn(".home-suggest-item.is-active", css)

    def test_real_place_addresses_match_source_metadata(self):
        migration = import_module("catalog.migrations.0006_populate_real_place_addresses")
        addresses = migration.REAL_PLACE_ADDRESSES
        self.assertEqual(len(addresses), 20)
        self.assertEqual(addresses["CS-REAL-23"], "湖南省长沙市芙蓉区人民东路391号")
        self.assertEqual(addresses["CS-REAL-32"], "湖南省长沙市开福区东风路22号")
