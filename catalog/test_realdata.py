from __future__ import annotations

import json
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from catalog.models import CatalogDataset, CatalogState, Place, PlaceVersion, TransportLeg

DATA_DIR = Path(__file__).resolve().parents[1] / "data/real/changsha"
V71_PREVIEW = DATA_DIR / "REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json"
V71_KEY = "REAL-DS-CS/2026-10-31.7.1-review"


def import_compiled(path: Path) -> dict:
    output = StringIO()
    call_command("import_real_catalog", path=str(path), apply=True, stdout=output)
    return json.loads(output.getvalue())


class RealDataCoordinateImportTests(TestCase):
    """真实景点编译导入器仅将带来源依据的参考坐标写入稳定景点记录。"""

    def test_v71_coordinate_source_and_duplicate_contract_reach_stable_places(self):
        report = import_compiled(V71_PREVIEW)
        self.assertEqual(report["dataset_key"], V71_KEY)
        self.assertEqual(report["counts"]["places_in_file"], 33)
        self.assertEqual(report["counts"]["coordinates_with_reference"], 31)
        self.assertEqual(report["counts"]["duplicate_records_disabled"], 1)

        dataset = CatalogDataset.objects.get(key=V71_KEY)
        self.assertEqual(dataset.title, "长沙真实景点候选资料（2026-10-31）")
        self.assertEqual(dataset.source_date.isoformat(), "2026-10-31")

        park = Place.objects.get(code="CS-REAL-32")
        self.assertEqual(park.latitude, 28.2180555556)
        self.assertEqual(park.longitude, 112.995)
        self.assertEqual(park.coordinate_status, "verified")
        self.assertIn("Wikidata", park.coordinate_source_name)
        self.assertEqual(park.coordinate_source_url, "https://www.wikidata.org/wiki/Q15909796")
        self.assertEqual(park.coordinate_source_date.isoformat(), "2026-10-31")
        park_position = park.latest_version().source_metadata["provenance"]["position"]
        self.assertEqual(park_position["crs"], "WGS84")
        self.assertEqual(park_position["point_role"], "park_area_reference_point_not_vehicle_entrance")
        self.assertFalse(park_position["entrance_verified"])

        origin = Place.objects.get(code="CS-START-PRESET-01")
        self.assertEqual(origin.coordinate_status, "verified")
        self.assertEqual(origin.latest_version().source_metadata["provenance"]["position"]["crs"], "WGS84")
        self.assertIn("研究者预设", origin.coordinate_source_name)
        self.assertEqual(origin.coordinate_source_url, "")
        self.assertIn("researcher_preset_city_origin", origin.latest_version().source_metadata["provenance"]["position"]["point_role"])

        missing = Place.objects.get(code="CS-REAL-13")
        self.assertEqual(missing.coordinate_status, "unknown")
        self.assertIsNone(missing.latitude)
        self.assertIsNone(missing.longitude)

        duplicate = Place.objects.get(code="CS-REAL-31")
        self.assertFalse(duplicate.is_enabled)
        self.assertFalse(duplicate.planning_allowed)
        self.assertEqual(duplicate.verification_status, "pending_verification")
        identity = duplicate.latest_version().source_metadata["provenance"]["duplicate_identity"]
        self.assertEqual(identity["duplicate_of"], "CS-REAL-04")
        self.assertFalse(identity["count_as_distinct_venue"])
        self.assertFalse(TransportLeg.objects.filter(from_place=duplicate).exists())
        self.assertFalse(TransportLeg.objects.filter(to_place=duplicate).exists())

    def test_v71_import_appends_versions_and_is_idempotent(self):
        prior_payload = json.loads(V71_PREVIEW.read_text(encoding="utf-8"))
        prior_payload["dataset"]["key"] = "REAL-DS-CS/2026-10-31.7-review"
        prior_payload["input_version"] = "REAL-DS-CS/2026-10-31.7-review"
        for place_row in prior_payload.get("places", []):
            if place_row.get("code") == "CS-REAL-26":
                place_row["source_date"] = "2026-10-30"
        for leg_row in prior_payload.get("legs", []):
            if leg_row.get("from_node_id") == "CS-REAL-04" and leg_row.get("to_node_id") == "CS-REAL-26":
                leg_row["duration_seconds"] = int(leg_row["duration_seconds"]) + 60
        with tempfile.TemporaryDirectory() as tmpdir:
            prior_path = Path(tmpdir) / "prior-preview.json"
            prior_path.write_text(json.dumps(prior_payload, ensure_ascii=False), encoding="utf-8")
            import_compiled(prior_path)
        place = Place.objects.get(code="CS-REAL-26")
        original_place_id = place.pk
        old_version = place.latest_version()
        old_version_values = {
            "pk": old_version.pk,
            "version_no": old_version.version_no,
            "ticket_status": old_version.ticket_status,
            "ticket_cents": old_version.ticket_cents,
            "source_metadata": old_version.source_metadata,
            "source_date": old_version.source_date,
        }
        old_leg = TransportLeg.objects.filter(
            from_place__code="CS-REAL-04", to_place__code="CS-REAL-26"
        ).latest("version_no")
        old_leg_values = {
            "pk": old_leg.pk,
            "version_no": old_leg.version_no,
            "seconds": old_leg.seconds,
            "distance_m": old_leg.distance_m,
            "source_name": old_leg.source_name,
            "source_note": old_leg.source_note,
            "source_date": old_leg.source_date,
        }

        first_v71 = import_compiled(V71_PREVIEW)
        place.refresh_from_db()
        old_version.refresh_from_db()
        old_leg.refresh_from_db()
        self.assertEqual(place.pk, original_place_id)
        self.assertEqual(place.dataset.key, V71_KEY)
        self.assertEqual(
            {
                "pk": old_version.pk,
                "version_no": old_version.version_no,
                "ticket_status": old_version.ticket_status,
                "ticket_cents": old_version.ticket_cents,
                "source_metadata": old_version.source_metadata,
                "source_date": old_version.source_date,
            },
            old_version_values,
        )
        self.assertGreater(place.latest_version().version_no, old_version_values["version_no"])
        self.assertEqual(
            {
                "pk": old_leg.pk,
                "version_no": old_leg.version_no,
                "seconds": old_leg.seconds,
                "distance_m": old_leg.distance_m,
                "source_name": old_leg.source_name,
                "source_note": old_leg.source_note,
                "source_date": old_leg.source_date,
            },
            old_leg_values,
        )
        self.assertEqual(first_v71["counts"]["places_in_file"], 33)
        self.assertGreater(first_v71["counts"]["versions_appended"], 0)
        self.assertGreater(first_v71["counts"]["legs_created"] + first_v71["counts"]["legs_appended"], 0)
        self.assertTrue(Place.objects.filter(code="CS-REAL-32", dataset__key=V71_KEY).exists())

        revision = CatalogState.current()
        second = import_compiled(V71_PREVIEW)
        self.assertEqual(second["counts"]["versions_appended"], 0)
        self.assertEqual(second["counts"]["versions_kept"], 33)
        self.assertEqual(second["counts"]["legs_appended"], 0)
        self.assertEqual(second["counts"]["legs_created"], 0)
        self.assertEqual(second["counts"]["legs_kept"], 812)
        self.assertEqual(CatalogState.current(), revision)
