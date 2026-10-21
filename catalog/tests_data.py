"""真实资料导入、完备性阻断与路段导入流程的回归。

全部在临时测试库上执行；使用项目内的事实文件（只证明历史存在性）与
明确标记的合成夹具，不导入任何虚构真实数据。
"""

from __future__ import annotations

import json
import tempfile
from datetime import date
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse

from catalog.models import CatalogDataset, CatalogState, Place, PlaceVersion, TransportLeg
from catalog.rules import closure_reason, completeness_flags, parse_closure_rules
from planning.models import PlanMode
from planning.testutils import T2TestCase

REAL_PATH = Path(__file__).resolve().parents[1] / "data" / "real" / "CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1.json"
FIXTURE_PATH = Path(__file__).resolve().parents[1] / "data" / "transport" / "legs-fixture-synthetic.json"
V71_PREVIEW = (Path(__file__).resolve().parents[1] / 'data/real/changsha/REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json')


def temp_json(payload: dict) -> Path:
    handle = tempfile.NamedTemporaryFile(prefix="t5_data_", suffix=".json", delete=False, mode="w", encoding="utf8")
    json.dump(payload, handle, ensure_ascii=False)
    handle.close()
    return Path(handle.name)


def run(command: str, **options):
    call_command(command, **options)


class RealCatalogImportTests(T2TestCase):
    def test_dry_run_writes_nothing_and_reports_missing_fields(self):
        before_places = Place.objects.count()
        before_versions = PlaceVersion.objects.count()
        out = temp_json({"placeholder": True})
        out.unlink()
        run("import_real_catalog", path=str(REAL_PATH), report=str(out), verbosity=0)
        self.assertEqual(Place.objects.count(), before_places)
        self.assertEqual(PlaceVersion.objects.count(), before_versions)
        report = json.loads(out.read_text(encoding="utf8"))
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["counts"]["places_in_file"], 20)
        self.assertEqual(len(report["missing_fields"]), 20)
        first = report["missing_fields"][0]
        self.assertIn("票价", first["missing"])
        self.assertIn("坐标", first["missing"])
        self.assertIn("接驳/路段依据", first["missing"])
        out.unlink(missing_ok=True)

    def test_apply_imports_pending_dataset_without_guessing(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        dataset = CatalogDataset.objects.get(key="CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1")
        self.assertFalse(dataset.is_synthetic)
        self.assertFalse(dataset.planning_ready)
        self.assertTrue(dataset.source_url.startswith("https://www.hunan.gov.cn/"))
        self.assertEqual(str(dataset.source_date), "2024-12-23")
        self.assertEqual(str(dataset.checked_at), "2026-10-26")

        places = Place.objects.filter(dataset=dataset)
        self.assertEqual(places.count(), 20)
        for place in places:
            self.assertFalse(place.is_synthetic, "真实名录被标成了合成")
            self.assertFalse(place.is_enabled)
            self.assertFalse(place.planning_allowed)
            self.assertEqual(place.verification_status, "pending_verification")
            self.assertEqual(place.coordinate_status, "unknown")
            self.assertIsNone(place.latitude)
            self.assertIsNone(place.longitude)

        version = places.first().latest_version()
        self.assertEqual(version.ticket_status, "unknown")
        self.assertIsNone(version.ticket_cents, "把未知票价补成了值")
        self.assertEqual(version.window_status, "unknown")
        self.assertEqual(version.open_windows, [], "把未知时窗补成了全天开放")
        self.assertEqual(version.duration_status, "unknown")
        self.assertIsNone(version.visit_duration_seconds)
        self.assertEqual(version.requires_reservation_status, "unknown")
        self.assertFalse(version.requires_reservation)
        self.assertEqual(version.rest_allowed_status, "unknown")
        self.assertEqual(version.duration_source_kind, "unknown")
        self.assertIn("未核实", version.closure_rules.get("note", ""))

    def test_reimport_is_idempotent_and_keeps_versions(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        versions_before = list(
            PlaceVersion.objects.filter(place__dataset__key="CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1")
            .order_by("pk")
            .values_list("pk", "version_no")
        )
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        versions_after = list(
            PlaceVersion.objects.filter(place__dataset__key="CS-OFFICIAL-LIST-2024-LOCAL-PENDING-1")
            .order_by("pk")
            .values_list("pk", "version_no")
        )
        self.assertEqual(versions_before, versions_after, "重复导入改写了已存在的版本")
        self.assertEqual(Place.objects.filter(is_synthetic=False).count(), 20)

    def test_pending_places_are_not_candidates_and_are_shown_separately(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        page = self.client.get(reverse("catalog:place_list"))
        detail_url = reverse("catalog:place_detail", args=["CS-REAL-01"])
        self.assertNotContains(page, f'href="{detail_url}"')
        self.assertEqual(page.context["rows"], [])
        self.assertTrue(any(row["place"].name == "长沙世界之窗" for row in page.context["pending_rows"]))
        demo = self.client.get(reverse("catalog:place_list") + "?source=demo")
        self.assertNotContains(demo, "合成甲景点")
        self.assertEqual(demo.context["rows"], [])
        detail = self.client.get(reverse("catalog:place_detail", args=["CS-REAL-01"]))
        self.assertContains(detail, "长沙世界之窗")
        self.assertContains(detail, "hunan.gov.cn")
        # 候选清单里不出现待核实景点
        candidates = self.client.get(reverse("planning:candidates"))
        self.assertNotIn("长沙世界之窗", candidates.content.decode("utf8"))

    def test_pending_place_detail_shows_source_and_completeness(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        page = self.client.get(reverse("catalog:place_detail", args=["CS-REAL-01"]))
        html = page.content.decode("utf8")
        self.assertIn("场馆参考资料", html)
        self.assertIn("hunan.gov.cn", html)
        self.assertIn("最近核对", html)
        self.assertIn("坐标未核实", html)
        self.assertIn("价格待核实", html)

    def test_file_claims_that_would_require_guessing_are_refused(self):
        base = json.loads(REAL_PATH.read_text(encoding="utf8"))
        cases = {
            "planning_ready": dict(base, planning_ready=True),
            "provider_route_data": dict(base, provider_route_data_included=True),
            "coordinates": dict(
                base,
                places=[dict(base["places"][0], coordinates={"lng": 112.9, "lat": 28.2})],
            ),
            "known_ticket": dict(base, places=[dict(base["places"][0], ticket_status="known")]),
            "reservation_guess": dict(base, places=[dict(base["places"][0], requires_reservation=False)]),
        }
        for label, payload in cases.items():
            path = temp_json(payload)
            with self.assertRaises(CommandError, msg=label):
                run("import_real_catalog", path=str(path), apply=True, verbosity=0)
            path.unlink(missing_ok=True)
        self.assertFalse(Place.objects.filter(is_synthetic=False).exists())


class TransportLegImportTests(T2TestCase):
    def test_dry_run_then_apply_then_idempotent(self):
        before = TransportLeg.objects.count()
        run("import_transport_legs", path=str(FIXTURE_PATH), verbosity=0)
        self.assertEqual(TransportLeg.objects.count(), before, "dry-run 写入了行")

        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, verbosity=0)
        created = TransportLeg.objects.count() - before
        self.assertEqual(created, 3)
        leg = TransportLeg.objects.get(from_place__code="SYN-A", to_place__code="SYN-C", version_no=2)
        self.assertEqual(leg.seconds, 720)
        self.assertIn("许可/引用", leg.source_note)
        self.assertEqual(str(leg.source_date), "2026-10-26")

        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, verbosity=0)
        self.assertEqual(TransportLeg.objects.count(), before + 3, "重复导入新增了行")

    def test_reverse_direction_is_not_auto_created(self):
        # 合成夹具的 30 条路段已覆盖所有方向，这里另加一个只在测试中存在的节点，
        # 用它验证「只导入文件里列出的方向、不自动补反向」。
        fixture_place = Place.objects.create(
            code="FIX-LEG-1",
            name="路段夹具节点（非真实数据）",
            kind="attraction",
            is_synthetic=True,
            is_enabled=False,
        )
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        payload = dict(
            base,
            dataset_id="FIX-LEGS-DIRECTION-1",
            legs=[{"from": "SYN-A", "to": fixture_place.code, "seconds": 300, "source_date": "2026-10-26"}],
        )
        path = temp_json(payload)
        out = temp_json({"placeholder": True})
        out.unlink()
        run("import_transport_legs", path=str(path), apply=True, report=str(out), verbosity=0)
        report = json.loads(out.read_text(encoding="utf8"))
        self.assertEqual(report["directions"], ["SYN-A->FIX-LEG-1"])
        self.assertIn("FIX-LEG-1->SYN-A", report["reverse_missing"])
        self.assertFalse(
            TransportLeg.objects.filter(from_place=fixture_place, to_place__code="SYN-A").exists(),
            "自动补出了反向路段",
        )
        path.unlink(missing_ok=True)
        out.unlink(missing_ok=True)

    def test_invalid_files_are_rejected_atomically(self):
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        bad_legs = {
            "self_leg": [{"from": "SYN-A", "to": "SYN-A", "seconds": 600}],
            "float_seconds": [{"from": "SYN-A", "to": "SYN-E", "seconds": 600.5}],
            "string_seconds": [{"from": "SYN-A", "to": "SYN-E", "seconds": "600"}],
            "zero_seconds": [{"from": "SYN-A", "to": "SYN-E", "seconds": 0}],
            "negative_seconds": [{"from": "SYN-A", "to": "SYN-E", "seconds": -60}],
            "unknown_place": [{"from": "SYN-A", "to": "NO-SUCH", "seconds": 600}],
            "duplicate": [
                {"from": "SYN-A", "to": "SYN-E", "seconds": 600},
                {"from": "SYN-A", "to": "SYN-E", "seconds": 700},
            ],
            "missing_date": [{"from": "SYN-A", "to": "SYN-E", "seconds": 600}],
        }
        before = TransportLeg.objects.count()
        for label, legs in bad_legs.items():
            payload = dict(base, legs=legs)
            if label != "missing_date":
                payload["source"] = dict(base["source"], source_date="2026-10-26")
            else:
                payload["source"] = {"title": "夹具", "source_date": ""}
            path = temp_json(payload)
            with self.assertRaises(CommandError, msg=label):
                run("import_transport_legs", path=str(path), apply=True, verbosity=0)
            path.unlink(missing_ok=True)
        self.assertEqual(TransportLeg.objects.count(), before, "非法文件产生了写入")

    def test_provider_data_requires_storage_permission_reference(self):
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        payload = dict(base, provider_data=True, storage_permission_reference="")
        path = temp_json(payload)
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)

    def test_same_version_with_different_seconds_is_refused(self):
        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, verbosity=0)
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        changed = [
            {"from": "SYN-A", "to": "SYN-C", "seconds": 999, "source_date": "2026-10-26"}
        ]
        path = temp_json(dict(base, legs=changed))
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)
        leg = TransportLeg.objects.get(from_place__code="SYN-A", to_place__code="SYN-C", version_no=2)
        self.assertEqual(leg.seconds, 720, "已存在的路段版本被改写")

    def test_older_version_is_refused(self):
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        path = temp_json(dict(base, version_no=1))
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)


class ImportIsolationTests(T2TestCase):
    """dry-run 零写入、类别隔离、完整来源幂等、升级不被降级。"""

    def signature(self) -> tuple:
        return (
            CatalogDataset.objects.count(),
            Place.objects.count(),
            PlaceVersion.objects.count(),
            TransportLeg.objects.count(),
            CatalogState.current(),
        )

    def test_both_commands_dry_run_have_no_database_writes(self):
        before = self.signature()
        run("import_real_catalog", path=str(REAL_PATH), verbosity=0)
        self.assertEqual(self.signature(), before, "真实名录 dry-run 写入了数据")
        run("import_transport_legs", path=str(FIXTURE_PATH), verbosity=0)
        self.assertEqual(self.signature(), before, "路段 dry-run 写入了数据")

    def test_dry_run_report_can_still_be_written(self):
        out = temp_json({"placeholder": True})
        out.unlink()
        before = self.signature()
        run("import_real_catalog", path=str(REAL_PATH), report=str(out), verbosity=0)
        self.assertEqual(self.signature(), before)
        self.assertTrue(out.exists(), "显式 --report 应当可以写报告文件（不算业务数据）")
        out.unlink(missing_ok=True)

    def test_synthetic_legs_cannot_target_real_nodes(self):
        dataset = CatalogDataset.objects.create(
            key="REAL-ISOLATED-QA", title="隔离测试真实分类", is_synthetic=False
        )
        for code in ("REAL-QA-A", "REAL-QA-B"):
            Place.objects.create(
                code=code, name=code, dataset=dataset, is_synthetic=False,
                is_enabled=False, planning_allowed=False,
            )
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        payload = dict(
            base,
            dataset_id=dataset.key,
            legs=[dict(base["legs"][0], **{"from": "REAL-QA-A", "to": "REAL-QA-B"})],
        )
        path = temp_json(payload)
        before = self.signature()
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)
        self.assertEqual(self.signature(), before)

    def test_existing_dataset_key_cannot_be_reinterpreted(self):
        CatalogDataset.objects.create(key="SYN-LEGS-FIXTURE-1", title="已存在的合成路段数据集", is_synthetic=True)
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        payload = dict(base, fixture=False, source=dict(base["source"], url="https://example.invalid/legs"))
        path = temp_json(payload)
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)

    def test_same_version_with_different_source_facts_is_refused(self):
        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, verbosity=0)
        base = json.loads(FIXTURE_PATH.read_text(encoding="utf8"))
        # 耗时相同，只换来源日期：不是同一份重投，必须换新版本号
        payload = dict(
            base,
            legs=[{"from": "SYN-A", "to": "SYN-C", "seconds": 720, "source_date": "2026-10-27"}],
        )
        path = temp_json(payload)
        before = TransportLeg.objects.count()
        with self.assertRaises(CommandError):
            run("import_transport_legs", path=str(path), apply=True, verbosity=0)
        path.unlink(missing_ok=True)
        self.assertEqual(TransportLeg.objects.count(), before)
        leg = TransportLeg.objects.get(from_place__code="SYN-A", to_place__code="SYN-C", version_no=2)
        self.assertEqual(str(leg.source_date), "2026-10-26", "旧来源被悄悄改掉了")

    def test_exact_replay_of_the_same_source_is_idempotent(self):
        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, verbosity=0)
        before = TransportLeg.objects.count()
        out = temp_json({"placeholder": True})
        out.unlink()
        run("import_transport_legs", path=str(FIXTURE_PATH), apply=True, report=str(out), verbosity=0)
        report = json.loads(out.read_text(encoding="utf8"))
        self.assertEqual(TransportLeg.objects.count(), before)
        self.assertEqual(report["counts"]["skipped_existing"], 3)
        out.unlink(missing_ok=True)

    def test_upgraded_real_place_is_not_downgraded_by_reimport(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        place = Place.objects.get(code="CS-REAL-01")
        place.verification_status = "verified"
        place.planning_allowed = True
        place.save(update_fields=["verification_status", "planning_allowed"])
        versions_before = PlaceVersion.objects.filter(place=place).count()

        out = temp_json({"placeholder": True})
        out.unlink()
        run("import_real_catalog", path=str(REAL_PATH), apply=True, report=str(out), verbosity=0)
        report = json.loads(out.read_text(encoding="utf8"))
        place.refresh_from_db()
        self.assertEqual(place.verification_status, "verified", "重导入把已核实条目降回待核实")
        self.assertTrue(place.planning_allowed)
        self.assertEqual(PlaceVersion.objects.filter(place=place).count(), versions_before)
        states = {item["code"]: item for item in report["existing_states"]}
        self.assertTrue(states["CS-REAL-01"]["kept"])
        self.assertEqual(states["CS-REAL-01"]["verification_label"], "已核实")
        self.assertGreaterEqual(report["counts"]["upgraded_kept"], 1)
        out.unlink(missing_ok=True)

    def test_real_catalog_requires_source_identity(self):
        base = json.loads(REAL_PATH.read_text(encoding="utf8"))
        cases = {
            "no_url": dict(base, source=dict(base["source"], url="")),
            "bad_url": dict(base, source=dict(base["source"], url="not-a-url")),
            "no_title": dict(base, source=dict(base["source"], title="")),
            "no_source_date": dict(base, source=dict(base["source"], source_date="")),
            "no_scope": dict(base, scope=""),
        }
        for label, payload in cases.items():
            path = temp_json(payload)
            with self.assertRaises(CommandError, msg=label):
                run("import_real_catalog", path=str(path), apply=True, verbosity=0)
            path.unlink(missing_ok=True)
        self.assertFalse(CatalogDataset.objects.filter(key=base["dataset_id"]).exists())


class ClosureAndCompletenessTests(T2TestCase):
    def _monday(self) -> date:
        day = date(2026, 10, 26)
        self.assertEqual(day.isoweekday(), 1, "用例前提：2026-10-26 必须是周一")
        return day

    def test_parse_closure_rules_validates(self):
        self.assertEqual(
            parse_closure_rules({"weekday_closed": [1], "closed_dates": ["2026-10-27"]})["weekday_closed"], [1]
        )
        for bad in (
            {"weekday_closed": [0]},
            {"weekday_closed": [8]},
            {"weekday_closed": ["1"]},
            {"closed_dates": ["2026/10/27"]},
            {"unknown": 1},
        ):
            with self.assertRaises(ValueError, msg=bad):
                parse_closure_rules(bad)

    def test_closure_reason_matches_weekday_and_date(self):
        rules = {"weekday_closed": [1], "closed_dates": ["2026-11-01"]}
        self.assertIn("周一", closure_reason(closure_rules=rules, place_name="博物馆", trip_date=date(2026, 10, 26)))
        self.assertEqual(closure_reason(closure_rules=rules, place_name="博物馆", trip_date=date(2026, 10, 27)), "")
        self.assertIn(
            "临时停开", closure_reason(closure_rules=rules, place_name="博物馆", trip_date=date(2026, 11, 1))
        )

    def test_monday_closure_blocks_formal_calculation(self):
        place = Place.objects.get(code="SYN-A")
        version = place.latest_version()
        PlaceVersion.objects.create(
            place=place,
            version_no=version.version_no + 1,
            ticket_status=version.ticket_status,
            ticket_cents=version.ticket_cents,
            duration_status=version.duration_status,
            visit_duration_seconds=version.visit_duration_seconds,
            window_status=version.window_status,
            open_windows=version.open_windows,
            requires_reservation=version.requires_reservation,
            rest_allowed=version.rest_allowed,
            requires_reservation_status=version.requires_reservation_status,
            rest_allowed_status=version.rest_allowed_status,
            duration_source_kind=version.duration_source_kind,
            closure_rules={"weekday_closed": [1], "note": "周一闭馆"},
            source_name="测试夹具",
            source_note="仅在测试中登记周一闭馆规则",
            source_date=date(2026, 10, 26),
        )
        trip = self.create_trip(trip_date="2026-10-26")
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        self.save_draft(trip, "SYN-A")
        trip.refresh_from_db()
        response = self.create_preview(trip, "SYN-A")
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        preview = trip.previews.order_by("-created_at").first()
        self.assertIsNotNone(preview)
        self.assertFalse(preview.result_snapshot["formally_passed"], "闭馆日期仍被判定为通过")
        codes = {item["code"] for item in preview.result_snapshot.get("conflicts", [])}
        self.assertIn("PLACE_CLOSED_ON_DATE", codes)
        # 未通过就不能采用
        response = self.adopt(trip, preview.pk, "closure-adopt")
        self.assertEqual(response.status_code, 409)

    def test_pending_place_in_order_blocks_calculation(self):
        run("import_real_catalog", path=str(REAL_PATH), apply=True, verbosity=0)
        run("import_real_catalog", path=str(V71_PREVIEW), apply=True, verbosity=0)
        pending = Place.objects.get(code="CS-REAL-13")
        version = pending.latest_version()
        origin = Place.objects.get(code="CS-START-PRESET-01")
        # 仅在测试库建立满足入口条件的来源同组起点；待核实景点仍保持停用。
        origin.is_enabled = True
        origin.planning_allowed = True
        origin.verification_status = "verified"
        origin.save()
        trip = self.create_trip(trip_date="2026-10-31")
        trip.refresh_from_db()
        from planning import services as planning_services

        planning_services.confirm_conditions(
            user=self.alice,
            trip=trip,
            expected_revision=trip.revision,
            data={
                "origin_code": origin.code,
                "depart_sod": 9 * 3600,
                "deadline_sod": 18 * 3600,
                "budget_cents": 10000,
                "interest_tags": ["历史"],
                "rest_intervals": [],
                "rest_node_codes": [],
                "candidate_codes": ["CS-REAL-13"],
                "must_visit_codes": ["CS-REAL-13"],
                "reservation_codes": ["CS-REAL-13"],
            },
        )
        trip.refresh_from_db()
        planning_services.save_draft_order(
            trip=trip, expected_revision=trip.revision, order=["CS-REAL-13"]
        )
        trip.refresh_from_db()
        response = self.create_preview(trip, "CS-REAL-13")
        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        preview = trip.previews.order_by("-created_at").first()
        self.assertFalse(preview.result_snapshot["formally_passed"])
        codes = {item["code"] for item in preview.result_snapshot.get("conflicts", [])}
        self.assertIn("CATALOG_NOT_PLANNABLE", codes)
        self.assertEqual(version.ticket_status, "unknown")
    def test_unknown_rules_block_calculation(self):
        place = Place.objects.get(code="SYN-B")
        version = place.latest_version()
        PlaceVersion.objects.create(
            place=place,
            version_no=version.version_no + 1,
            ticket_status=version.ticket_status,
            ticket_cents=version.ticket_cents,
            duration_status=version.duration_status,
            visit_duration_seconds=version.visit_duration_seconds,
            window_status=version.window_status,
            open_windows=version.open_windows,
            requires_reservation=False,
            rest_allowed=False,
            requires_reservation_status="unknown",
            rest_allowed_status="unknown",
            duration_source_kind=version.duration_source_kind,
            closure_rules={},
            source_name="测试夹具",
            source_date=date(2026, 10, 26),
        )
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        self.save_draft(trip, "SYN-A,SYN-B")
        trip.refresh_from_db()
        self.create_preview(trip, "SYN-A,SYN-B")
        trip.refresh_from_db()
        preview = trip.previews.order_by("-created_at").first()
        self.assertFalse(preview.result_snapshot["formally_passed"])
        codes = {item["code"] for item in preview.result_snapshot.get("conflicts", [])}
        self.assertIn("PLACE_RULES_UNKNOWN", codes)
        messages = " ".join(item["message"] for item in preview.result_snapshot["conflicts"])
        self.assertIn("未知不能当作", messages)

    def test_completeness_flags_are_honest(self):
        pending_version = Place.objects.get(code="SYN-A").latest_version()
        flags = completeness_flags(pending_version)
        # 合成夹具是人工工程参数，不应被说成官方实测
        self.assertIn("游览时长不是官方实测来源", flags)
        self.assertIn("未登记任何闭馆/停开日期规则", flags)
        self.assertNotIn("票价未知", flags)
        self.assertEqual(completeness_flags(None), ["没有任何资料版本"])
