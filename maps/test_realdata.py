from __future__ import annotations

from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from catalog.models import Place
from maps.places import build_map_payload, point_from_place, points_for_codes

DOCS = (Path(__file__).resolve().parents[1] / 'data/real/changsha')
V71_PREVIEW = DOCS / "REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json"


class RealDataV8MapPayloadTests(TestCase):
    def setUp(self):
        call_command("import_real_catalog", path=str(V71_PREVIEW), apply=True, verbosity=0)

    def test_real_map_payload_keeps_raw_wgs84_and_source_role(self):
        points = points_for_codes(
            ["CS-REAL-26", "CS-REAL-32"],
            origin_code="CS-START-PRESET-01",
        )
        payload = build_map_payload(points=points)
        mapped = {point["code"]: point for point in payload["points"]}
        park = mapped["CS-REAL-32"]
        self.assertEqual(park["coordinate_system"], "WGS84")
        self.assertEqual(park["longitude"], 112.995)
        self.assertEqual(park["latitude"], 28.2180555556)
        self.assertEqual(park["coordinate_source_url"], "https://www.wikidata.org/wiki/Q15909796")
        self.assertEqual(park["position_role"], "park_area_reference_point_not_vehicle_entrance")
        self.assertFalse(park["entrance_verified"])
        self.assertIn("静态 OSRM", payload["dataset_note"])
        self.assertIn("OpenStreetMap", payload["dataset_note"])
        self.assertIn("不绘制连线", payload["route_note"])

    def test_unknown_and_synthetic_coordinates_remain_unlocatable(self):
        unknown = Place.objects.get(code="CS-REAL-13")
        point = point_from_place(unknown)
        self.assertFalse(point.locatable)
        self.assertEqual(point.reason, "坐标未核实")

        synthetic = Place.objects.create(
            code="SYN-MAP-TEST",
            name="合成地图测试点",
            kind="attraction",
            is_synthetic=True,
            latitude=28.2,
            longitude=112.9,
            coordinate_status="verified",
            coordinate_source_name="夹具坐标",
        )
        payload = build_map_payload(points=[point_from_place(synthetic), point])
        self.assertEqual(payload["points"], [])
        reasons = {item["name"]: item["reason"] for item in payload["unlocatable"]}
        self.assertIn("合成数据节点不参与真实定位", reasons["合成地图测试点"])
        self.assertEqual(reasons[unknown.name], "坐标未核实")
