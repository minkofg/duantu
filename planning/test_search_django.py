"""遗传算法的 Django 入口测试：预览/采用/开始、幂等、越权、竞争与失败留痕。"""

from __future__ import annotations

import sqlite3
import threading
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import Client, TransactionTestCase
from django.urls import reverse

from catalog.models import CatalogState, Place, PlaceVersion
from planning import calc_adapter, request_log, search_services
from planning.models import (
    GenerationRequest,
    GenerationSource,
    IdempotencyRecord,
    PlanKind,
    Preview,
    SearchRun,
    SearchStatus,
    Trip,
)
from planning.testutils import PASSWORD, T2TestCase, import_catalog, make_users, seed_candidates

SMALL = {
    "population": 16,
    "max_generations": 6,
    "max_submissions": 400,
    "seed": 20261025,
}


class SearchConstraintTests(T2TestCase):
    """修正 1—3：完整条件进入评价、已结束拒绝、混合快照拒绝。"""

    def ga(self, trip: Trip, key: str, **overrides):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": key}
        data.update(SMALL)
        data.update(overrides)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), data)

    def run_for(self, trip: Trip) -> SearchRun:
        return trip.search_runs.latest("pk")

    def test_missing_forecast_blocks_success(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(
            self.report(
                trip, "active-a", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
                arrive="10:00", visit_start="10:00",
            ).status_code,
            302,
        )
        self.assertEqual(self.ga(trip, "ga-no-forecast").status_code, 302)
        run = self.run_for(trip)
        self.assertNotEqual(run.status, SearchStatus.SUCCEEDED)
        self.assertIsNone(run.preview_id)
        trip.refresh_from_db()
        self.assertIsNone(trip.estimated_leave_sod)
        self.assertEqual(trip.visits.get(place__code="SYN-A").visit_start_sod, 36000)

    def test_left_early_mandatory_requirement_is_not_dropped(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(
            self.report(
                trip, "left-a", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
                arrive="10:00", visit_start="10:00", leave="11:00", result="left_early", payment_yuan="30",
            ).status_code,
            302,
        )
        self.assertEqual(self.ga(trip, "ga-left-early").status_code, 302)
        run = self.run_for(trip)
        self.assertNotEqual(run.status, SearchStatus.SUCCEEDED, "中途离开的必去景点不能从搜索要求里消失")
        self.assertIsNone(run.preview_id)
        trip.refresh_from_db()
        self.assertIn("SYN-A", trip.current_condition.must_visit_codes)

    def test_search_input_carries_full_must_visit_and_candidates(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "left-a2", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="11:00", result="left_early",
        )
        trip.refresh_from_db()
        search_input, _snapshot = search_services.compile_search_input(
            trip=trip, condition=trip.current_condition, mode="remaining"
        )
        self.assertNotIn("SYN-A", search_input.searchable_ids, "已访问景点不进入可变基因")
        self.assertIn("SYN-A", search_input.must_visit_ids, "完整必去要求必须进入统一核算")
        self.assertEqual(search_input.searchable_must_visit_ids, ())
        self.assertEqual(set(search_input.candidate_ids), set(trip.current_condition.candidate_codes))

    def test_adapter_conflicts_are_recorded_on_the_run(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "active-b", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00",
        )
        self.assertEqual(self.ga(trip, "ga-adapter-conflict").status_code, 302)
        run = self.run_for(trip)
        codes = {item["code"] for item in (run.best_result.get("conflicts") or [])}
        summary = run.best_result.get("summary") or {}
        adapter = {item["code"] for item in (summary.get("adapter_conflicts") or [])}
        self.assertTrue(
            "CURRENT_ACTIVITY_NEEDS_FORECAST" in codes or "CURRENT_ACTIVITY_NEEDS_FORECAST" in adapter,
            run.best_result,
        )

    def test_finished_trip_rejects_new_search(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(self.finish(trip).status_code, 302)
        response = self.ga(trip, "ga-finished")
        self.assertNotEqual(response.status_code, 302, "已结束行程仍生成新方案")
        self.assertLess(response.status_code, 500)
        self.assertEqual(trip.search_runs.count(), 0)

    def test_idempotent_replay_still_works_after_finish(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "ga-replay-finish").status_code, 302)
        run = self.run_for(trip)
        self.adopt(trip, run.preview_id, "adopt-replay-finish")
        self.start(trip, "start-replay-finish")
        self.finish(trip, "finish-replay-finish")

        with patch.object(search_services, "run_measured_search", side_effect=AssertionError("不应重新搜索")):
            again = self.ga(trip, "ga-replay-finish")
        self.assertEqual(again.status_code, 302)
        self.assertEqual(trip.search_runs.count(), 1)

    def test_mixed_catalog_snapshot_cannot_produce_success(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        original = calc_adapter._node_from
        changed: list[str] = []

        def disable_after_read(place, version, tags=None, **kwargs):
            result = original(place, version, tags, **kwargs)
            if place.code == "SYN-A" and not changed:
                place.is_enabled = False
                place.save(update_fields=["is_enabled"])
                changed.append(place.code)
            return result

        with patch.object(calc_adapter, "_node_from", side_effect=disable_after_read):
            response = self.ga(trip, "ga-mixed-snapshot")

        self.assertEqual(changed, ["SYN-A"])
        self.assertEqual(response.status_code, 302)
        run = self.run_for(trip)
        self.assertNotEqual(run.status, SearchStatus.SUCCEEDED, "混合资料快照被保存成成功运行")
        self.assertIn("混合快照", run.failure_reason)
        self.assertIsNone(run.preview_id)
        self.assertTrue(run.generations, "失败运行也要保留逐代摘要")
        self.assertTrue(run.counts, "失败运行也要保留计数")

    def test_run_detail_is_reachable_and_consistent(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "ga-detail").status_code, 302)
        run = self.run_for(trip)
        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("逐代摘要", html)
        self.assertIn("核算入口异常", html)
        if run.status == SearchStatus.SUCCEEDED:
            self.assertIn("进入比较与采用", html)


class SearchIdempotencyTests(T2TestCase):
    """收尾 1：跨状态重放与跨行程同键。"""

    def ga(self, trip: Trip, key: str, **overrides):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": key}
        data.update(SMALL)
        data.update(overrides)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), data)

    def test_replay_after_the_plan_is_started_returns_the_original_success(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "cross-state").status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(self.adopt(trip, run.preview_id, "cross-state-adopt").status_code, 302)
        self.assertEqual(self.start(trip, "cross-state-start").status_code, 302)

        with patch.object(search_services, "run_measured_search", side_effect=AssertionError("状态改变后的重放又搜索")):
            again = self.ga(trip, "cross-state")
        self.assertEqual(again.status_code, 302, "幂等载荷混入当前 mode，状态变化后重放不再返回原成功")
        self.assertEqual(trip.search_runs.count(), 1)

    def test_same_key_on_another_trip_is_not_a_server_error(self):
        first = self.ready_trip(order="SYN-A", rests=())
        second = self.ready_trip(order="SYN-B", rests=())
        self.assertEqual(self.ga(first, "same-key").status_code, 302)
        first_run = first.search_runs.first()

        self.client.raise_request_exception = False
        response = self.ga(second, "same-key")
        self.assertLess(response.status_code, 500, "SearchRun 唯一键与幂等命名空间不一致")
        self.assertEqual(response.status_code, 302)

        # 保留原运行，且不错误返回另一个行程的内容
        self.assertEqual(first.search_runs.count(), 1)
        self.assertEqual(first.search_runs.first().pk, first_run.pk)
        self.assertEqual(second.search_runs.count(), 1)
        self.assertNotEqual(second.search_runs.first().pk, first_run.pk)

    def test_idempotency_scope_and_unique_constraint_agree(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "scope-check").status_code, 302)
        record = IdempotencyRecord.objects.get(owner=self.alice, scope=f"ga:{trip.pk}", key="scope-check")
        self.assertEqual(record.scope, f"ga:{trip.pk}")
        self.assertEqual(
            SearchRun._meta.unique_together,
            (("owner", "trip", "request_key"),),
            "数据库唯一约束必须与幂等命名空间一致",
        )


class SearchReplayTests(T2TestCase):
    """收尾 2：从持久化的完整输入重放。"""

    def ga(self, trip: Trip, key: str, **overrides):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": key}
        data.update(SMALL)
        data.update(overrides)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), data)

    def test_run_persists_the_full_input_and_version_references(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "snapshot-saved").status_code, 302)
        run = trip.search_runs.first()
        self.assertTrue(run.has_replay_basis)
        snapshot = run.input_snapshot
        self.assertEqual(snapshot["budget_cents"], trip.current_condition.budget_cents)
        self.assertEqual(snapshot["searchable_ids"], list(trip.current_condition.candidate_codes))
        self.assertTrue(snapshot["nodes"], "必须保存本次实际使用的节点快照")
        self.assertTrue(snapshot["legs"], "必须保存本次实际使用的路段快照")
        self.assertEqual(run.used_versions["SYN-A"], Place.objects.get(code="SYN-A").latest_version().pk)
        self.assertTrue(run.used_legs)

    def test_replay_reproduces_the_original_after_business_data_changes(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        self.assertEqual(self.ga(trip, "replay-stable").status_code, 302)
        run = trip.search_runs.first()
        original_route = list(run.best_order)
        original_counts = dict(run.counts)
        original_budget = run.input_snapshot["budget_cents"]

        # 原运行之后：改条件、改资料
        self.confirm(trip, budget="999.00", rests=())
        latest = Place.objects.get(code="SYN-A").latest_version()
        PlaceVersion.objects.create(
            place=latest.place,
            version_no=latest.version_no + 1,
            ticket_status=latest.ticket_status,
            ticket_cents=9999,
            duration_status=latest.duration_status,
            visit_duration_seconds=latest.visit_duration_seconds,
            window_status=latest.window_status,
            open_windows=latest.open_windows,
            source_name="重放期间的后台更新",
        )

        trip.refresh_from_db()
        replay = search_services.replay_search_run(run=run)
        self.assertEqual(replay["replay_best_order"], original_route)
        self.assertTrue(replay["matches_route"])
        self.assertTrue(replay["matches_status"])
        self.assertTrue(all(replay["counts_match"].values()), replay["counts_match"])
        self.assertEqual(replay["replay_counts"]["submissions"], original_counts["submissions"])
        self.assertEqual(run.input_snapshot["budget_cents"], original_budget, "重放必须读原快照而不是当前条件")

    def test_replay_page_shows_the_comparison(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "replay-page").status_code, 302)
        run = trip.search_runs.first()
        page = self.client.post(reverse("planning:ga_run_replay", args=[trip.pk, run.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "按原种子与参数重放")
        self.assertContains(page, "与原路线一致")

    def test_legacy_run_without_snapshot_is_marked_not_replayable(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "legacy").status_code, 302)
        run = trip.search_runs.first()
        SearchRun.objects.filter(pk=run.pk).update(input_snapshot={})
        run.refresh_from_db()
        self.assertFalse(run.has_replay_basis)

        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertContains(page, "历史依据缺失，无法重放")
        response = self.client.post(reverse("planning:ga_run_replay", args=[trip.pk, run.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "历史依据缺失，无法重放")

    def test_replay_is_owner_only(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "replay-owner").status_code, 302)
        run = trip.search_runs.first()
        other = Client()
        other.force_login(self.bob)
        self.assertEqual(other.post(reverse("planning:ga_run_replay", args=[trip.pk, run.pk])).status_code, 404)

    def test_replay_keeps_original_basis_for_failed_runs(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        original = calc_adapter._node_from
        changed: list[str] = []

        def disable_after_read(place, version, tags=None, **kwargs):
            result = original(place, version, tags, **kwargs)
            if place.code == "SYN-A" and not changed:
                place.is_enabled = False
                place.save(update_fields=["is_enabled"])
                changed.append(place.code)
            return result

        with patch.object(calc_adapter, "_node_from", side_effect=disable_after_read):
            self.assertEqual(self.ga(trip, "failed-basis").status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(run.status, SearchStatus.FAILED)
        self.assertTrue(run.has_replay_basis, "失败运行也要保留原依据")
        self.assertTrue(run.generations)
        replay = search_services.replay_search_run(run=run)
        self.assertTrue(replay["counts_match"]["submissions"])


class SearchPageConsistencyTests(T2TestCase):
    """收尾 3：页面结论与提示一致、合法 0 不被显示成空缺。"""

    def ga(self, trip: Trip, key: str, **overrides):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": key}
        data.update(SMALL)
        data.update(overrides)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), data)

    def test_run_detail_shows_the_adapter_block_reason(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "active-a", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00",
        )
        self.assertEqual(self.ga(trip, "adapter-visible").status_code, 302)
        run = trip.search_runs.first()
        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "CURRENT_ACTIVITY_NEEDS_FORECAST")
        self.assertContains(page, "请先报告预计离开")
        self.assertContains(page, "执行状态阻断")

    def test_formal_pass_uses_the_merged_conclusion(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "active-b", current="11:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00",
        )
        self.assertEqual(self.ga(trip, "merged-conclusion").status_code, 302)
        payload = trip.search_runs.first().best_result
        self.assertFalse(payload["formally_passed"], "适配阻断必须让最终结论为不通过")
        self.assertIn("raw_formally_passed", payload)
        self.assertTrue(payload["next_step"])

    def test_zero_is_not_displayed_as_missing(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "zero-display").status_code, 302)
        run = trip.search_runs.first()
        SearchRun.objects.filter(pk=run.pk).update(
            counts={**run.counts, "elite_evaluated": 0, "errors": 0},
            generations=[
                {
                    "generation": 0,
                    "submissions": 1,
                    "best_rank": 0,
                    "best_interest": 0,
                    "best_planned": 0,
                    "best_drive_seconds": 0,
                    "feasible_found": 0,
                    "best_order": [],
                }
            ],
        )
        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        html = page.content.decode("utf-8")
        summary = html.split("逐代摘要")[1]
        body = summary.split("<tbody>")[1].split("</tbody>")[0]
        row = body.split("<tr>")[1].split("</tr>")[0]
        cells = []
        for chunk in row.split("<td")[1:]:
            text = chunk.split(">", 1)[1] if ">" in chunk else chunk
            cells.append(text.split("</td>")[0].strip())
        self.assertEqual(
            cells[:6],
            ["0", "1", "0", "0", "0", "0"],
            "代/提交/名次/兴趣分/景点数/交通秒 的合法 0 必须原样显示",
        )

    def test_stop_reason_has_a_chinese_label(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "stop-label").status_code, 302)
        run = trip.search_runs.first()
        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertContains(page, run.stop_reason_label)
        self.assertContains(page, run.stop_reason)

    def test_tables_are_locally_scrollable_for_narrow_screens(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "narrow").status_code, 302)
        run = trip.search_runs.first()
        for url in (
            reverse("planning:trip_detail", args=[trip.pk]),
            reverse("planning:ga_runs", args=[trip.pk]),
            reverse("planning:ga_run_detail", args=[trip.pk, run.pk]),
        ):
            html = self.client.get(url).content.decode("utf-8")
            self.assertIn("table-responsive", html, url)

    def test_route_is_shown_with_place_names(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        self.assertEqual(self.ga(trip, "route-names").status_code, 302)
        run = trip.search_runs.first()
        page = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        names = {place.code: place.name for place in Place.objects.all()}
        if run.best_order:
            # 第28轮：主视图按**景点名**展示顺序（不再带编码）；
            # 内部编码顺序仍保留在技术详情里可查，语义与可审计性不变。
            self.assertContains(page, " → ".join(names.get(code, code) for code in run.best_order))
            self.assertContains(page, ",".join(run.best_order))


class SearchEntryTests(T2TestCase):
    def ga(self, trip: Trip, key: str, **overrides):
        trip.refresh_from_db()
        data = {"expected_revision": trip.revision, "request_key": key}
        data.update(SMALL)
        data.update(overrides)
        return self.client.post(reverse("planning:ga_search", args=[trip.pk]), data)

    def ready(self, order: str = "SYN-A,SYN-B") -> Trip:
        return self.ready_trip(order=order, rests=())

    def test_initial_search_creates_a_preview_without_adopting(self):
        trip = self.ready()
        response = self.ga(trip, "ga-initial")
        self.assertEqual(response.status_code, 302)

        run = trip.search_runs.first()
        self.assertIsNotNone(run)
        self.assertEqual(run.status, SearchStatus.SUCCEEDED)
        self.assertEqual(run.kind, "initial")
        self.assertEqual(run.source, "manual")
        self.assertTrue(run.best_order)
        self.assertIsNotNone(run.preview)
        self.assertEqual(run.counts["final_verifications"], 1)
        self.assertEqual(run.counts["submissions"], run.counts["calculations"] + run.counts["cache_hits"])
        self.assertLessEqual(run.counts["submissions"], 400)

        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id, "生成方案不能自动采用")
        self.assertEqual(trip.status, "not_started")

    def test_generated_preview_can_be_compared_and_adopted(self):
        trip = self.ready()
        self.assertEqual(self.ga(trip, "ga-adopt").status_code, 302)
        run = trip.search_runs.first()
        preview = run.preview

        compare = self.client.get(reverse("planning:compare", args=[trip.pk, preview.pk]))
        self.assertEqual(compare.status_code, 200)

        trip.refresh_from_db()
        adopted = self.client.post(
            reverse("planning:adopt", args=[trip.pk]),
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "adopt-ga"},
        )
        self.assertEqual(adopted.status_code, 302)
        trip.refresh_from_db()
        self.assertIsNotNone(trip.adopted_plan_id)
        self.assertEqual(trip.adopted_plan.kind, PlanKind.ADOPTED)
        self.assertEqual(list(trip.adopted_plan.order), run.best_order)

    def test_initial_search_then_start_keeps_facts_unchanged(self):
        trip = self.ready()
        self.assertEqual(self.ga(trip, "ga-start").status_code, 302)
        preview = trip.search_runs.first().preview
        trip.refresh_from_db()
        self.client.post(
            reverse("planning:adopt", args=[trip.pk]),
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "adopt-1"},
        )
        trip.refresh_from_db()
        started = self.client.post(
            reverse("execution:start", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "start-1"},
        )
        self.assertEqual(started.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.status, "in_progress")
        self.assertEqual(trip.visits.count(), 0)
        self.assertEqual(trip.payments.count(), 0)

    def test_remaining_search_uses_execution_facts_and_creates_a_preview(self):
        trip = self.adopted_started_trip(order="SYN-A,SYN-B", rests=())
        self.report(
            trip, "done-a", current="12:00", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="12:00", result="completed",
        )
        trip.refresh_from_db()
        visits_before = trip.visits.count()

        self.assertEqual(self.ga(trip, "ga-remaining").status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(run.kind, "remaining")
        self.assertNotIn("SYN-A", run.best_order, "已完成的景点不进入剩余可变基因")
        self.assertIsNotNone(run.preview)

        trip.refresh_from_db()
        self.assertEqual(trip.visits.count(), visits_before, "搜索不修改实际事实")
        self.assertEqual(trip.adopted_plan_id, run.plan_version_id or trip.adopted_plan_id)

    def test_remaining_search_can_be_adopted(self):
        trip = self.adopted_started_trip(order="SYN-A,SYN-B", rests=())
        self.report(
            trip, "done-a2", current="12:00", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="12:00", result="completed",
        )
        self.assertEqual(self.ga(trip, "ga-remaining-adopt").status_code, 302)
        preview = trip.search_runs.first().preview
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:adopt", args=[trip.pk]),
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": "adopt-rem"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trip.plans.filter(kind=PlanKind.ADOPTED).count(), 2)

    def test_replay_returns_the_original_run_without_searching_again(self):
        trip = self.ready()
        self.assertEqual(self.ga(trip, "ga-replay").status_code, 302)
        run = trip.search_runs.first()
        count_before = trip.search_runs.count()

        with patch.object(search_services, "run_measured_search", side_effect=AssertionError("不应重新搜索")):
            again = self.ga(trip, "ga-replay")

        self.assertEqual(again.status_code, 302)
        self.assertEqual(trip.search_runs.count(), count_before)
        self.assertEqual(trip.search_runs.first().pk, run.pk)
        self.assertEqual(trip.search_runs.first().best_order, run.best_order)

    def test_same_key_with_different_payload_is_refused(self):
        trip = self.ready()
        self.assertEqual(self.ga(trip, "ga-fixed").status_code, 302)
        conflict = self.ga(trip, "ga-fixed", seed=999)
        self.assertEqual(conflict.status_code, 409)

    def test_budget_above_the_hard_cap_is_rejected(self):
        trip = self.ready()
        response = self.ga(trip, "ga-too-big", max_submissions=4001)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "4000", status_code=400)
        self.assertEqual(trip.search_runs.count(), 0)

    def test_invalid_parameter_ranges_are_rejected(self):
        trip = self.ready()
        for field, value in (("population", 1), ("tournament_size", 1), ("crossover_rate", 1.5), ("max_generations", 0)):
            response = self.ga(trip, f"ga-bad-{field}", **{field: value})
            self.assertEqual(response.status_code, 400, field)
        self.assertEqual(trip.search_runs.count(), 0)

    def test_missing_request_key_is_rejected(self):
        trip = self.ready()
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": trip.revision, **SMALL},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(trip.search_runs.count(), 0)

    def test_search_without_a_condition_is_rejected(self):
        trip = self.create_trip()
        trip.refresh_from_db()
        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "ga-no-condition", **SMALL},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(trip.search_runs.count(), 0)

    def test_run_list_and_detail_are_owner_only(self):
        trip = self.ready()
        self.assertEqual(self.ga(trip, "ga-own").status_code, 302)
        run = trip.search_runs.first()

        listing = self.client.get(reverse("planning:ga_runs", args=[trip.pk]))
        self.assertEqual(listing.status_code, 200)
        detail = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "逐代摘要")

        other = Client()
        other.force_login(self.bob)
        self.assertEqual(other.get(reverse("planning:ga_runs", args=[trip.pk])).status_code, 404)
        self.assertEqual(other.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk])).status_code, 404)
        self.assertEqual(
            other.post(reverse("planning:ga_search", args=[trip.pk]), {"expected_revision": 0, "request_key": "x"}).status_code,
            404,
        )

    def test_get_on_the_search_endpoint_is_rejected(self):
        trip = self.ready()
        self.assertEqual(self.client.get(reverse("planning:ga_search", args=[trip.pk])).status_code, 405)

    def test_workbench_shows_the_ga_entry(self):
        trip = self.ready()
        page = self.client.get(reverse("planning:trip_detail", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        # 第27轮：GA 入口改名为主按钮「使用默认参数生成」，算法参数折进高级参数；
        # 语义不变——入口仍在本页、仍指向同一个 GA 提交端点、不调用模型。
        self.assertIn("使用默认参数生成", html)
        self.assertIn("高级参数（可选，不展开就用默认值）", html)
        self.assertIn(reverse("planning:ga_search", args=[trip.pk]), html)
        self.assertIn("只跑本地遗传算法，不调用模型、不请求地图", html)

    def test_stale_page_revision_is_refused_and_the_run_is_kept(self):
        trip = self.ready()
        stale_revision = trip.revision
        self.save_draft(trip, "SYN-A")
        trip.refresh_from_db()

        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": stale_revision, "request_key": "ga-stale", **SMALL},
        )
        self.assertEqual(response.status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(run.status, SearchStatus.FAILED)
        self.assertIn("页面已过期", run.failure_reason)
        self.assertIsNone(run.preview)

    def test_catalog_change_during_search_is_recorded_and_not_overwritten(self):
        trip = self.ready()
        trip.refresh_from_db()

        def mutate_catalog(*args, **kwargs):
            place = Place.objects.get(code="SYN-B")
            place.is_enabled = False
            place.save(update_fields=["is_enabled"])
            return original(*args, **kwargs)

        original = search_services.run_measured_search
        with patch.object(search_services, "run_measured_search", side_effect=mutate_catalog):
            response = self.ga(trip, "ga-catalog-race")

        self.assertEqual(response.status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(run.status, SearchStatus.FAILED)
        self.assertIn("公共资料已变化", run.failure_reason)
        self.assertIsNone(run.preview)
        trip.refresh_from_db()
        self.assertIsNone(trip.adopted_plan_id)

    def test_no_feasible_run_keeps_the_record_and_offers_no_preview(self):
        trip = self.create_trip()
        self.confirm(trip, budget="1.00", rests=(), deadline="10:30")
        trip.refresh_from_db()
        self.assertEqual(self.ga(trip, "ga-infeasible").status_code, 302)

        run = trip.search_runs.first()
        self.assertEqual(run.status, SearchStatus.NO_FEASIBLE)
        self.assertIsNone(run.preview)
        self.assertTrue(run.best_result["not_found_within_budget"])
        detail = self.client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk]))
        self.assertContains(detail, "预算内未发现可行方案")
        self.assertContains(detail, "不代表所有方案都无解")

    def test_development_source_is_recorded_separately(self):
        """HTTP 入口固定为日常来源；开发/固定实验只能从受控服务入口写入。"""

        trip = self.ready()
        # 普通 POST 里塞 source=development 不生效：入口不读表单里的来源
        self.assertEqual(self.ga(trip, "ga-dev", source="development").status_code, 302)
        run = trip.search_runs.first()
        self.assertEqual(run.source, "manual")
        self.assertEqual(GenerationRequest.objects.get(request_key="ga-dev").source, GenerationSource.MANUAL)

        # 受控服务入口（管理命令/实验脚本走的同一条路径）可以显式标注来源
        trip.refresh_from_db()
        params, seed = search_services.parse_params(dict(SMALL))
        search_services.run_genetic_search(
            user=self.alice,
            trip=trip,
            expected_revision=trip.revision,
            params=params,
            seed=seed,
            request_key="ga-dev-controlled",
            source=request_log.SOURCE_DEVELOPMENT,
        )
        controlled = trip.search_runs.order_by("-id").first()
        self.assertEqual(controlled.source, "development")
        self.assertEqual(
            GenerationRequest.objects.get(request_key="ga-dev-controlled").source, GenerationSource.DEVELOPMENT
        )

        # 不认识的来源字符串一律收敛成日常来源，不照抄
        trip.refresh_from_db()
        search_services.run_genetic_search(
            user=self.alice,
            trip=trip,
            expected_revision=trip.revision,
            params=params,
            seed=seed,
            request_key="ga-dev-bogus",
            source="experiment-hacked",
        )
        self.assertEqual(trip.search_runs.order_by("-id").first().source, "manual")
        self.assertEqual(
            GenerationRequest.objects.get(request_key="ga-dev-bogus").source, GenerationSource.MANUAL
        )


class SearchLockTests(TransactionTestCase):
    """SQLite 锁冲突下不能 500，也不能产生半份记录。"""

    def setUp(self):
        import_catalog()
        self.alice, self.bob = make_users()
        seed_candidates(self.alice)
        self.client = Client()
        self.client.force_login(self.alice)
        self.database_name = settings.DATABASES["default"]["NAME"]

    def _ready_trip(self) -> Trip:
        from planning.testutils import ready_trip

        return ready_trip(self.client, self.alice, order="SYN-A", rests=())

    def test_locked_database_returns_structured_busy(self):
        trip = self._ready_trip()
        trip.refresh_from_db()
        before = trip.search_runs.count()

        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=300;")
        blocker = sqlite3.connect(self.database_name, timeout=0.3)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            blocker.execute("UPDATE planning_trip SET name = name WHERE id = ?", (trip.pk,))
            response = self.client.post(
                reverse("planning:ga_search", args=[trip.pk]),
                {"expected_revision": trip.revision, "request_key": "ga-locked", **SMALL},
            )
        finally:
            blocker.rollback()
            blocker.close()
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA busy_timeout=20000;")

        self.assertNotEqual(response.status_code, 500)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "STORAGE_BUSY", status_code=409)
        trip.refresh_from_db()
        self.assertEqual(trip.search_runs.count(), before)

    def test_search_succeeds_after_the_lock_is_released(self):
        trip = self._ready_trip()
        trip.refresh_from_db()
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=300;")
        blocker = sqlite3.connect(self.database_name, timeout=0.3)
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute("UPDATE planning_trip SET name = name WHERE id = ?", (trip.pk,))
        blocked = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "ga-blocked", **SMALL},
        )
        blocker.rollback()
        blocker.close()
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=20000;")

        self.assertEqual(blocked.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.search_runs.count(), 0)

        response = self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "ga-after-lock", **SMALL},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trip.search_runs.count(), 1)


class SearchAdminVisibilityTests(T2TestCase):
    def test_admin_cannot_see_other_peoples_search_runs(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        self.client.post(
            reverse("planning:ga_search", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "ga-admin", **SMALL},
        )
        run = trip.search_runs.first()

        admin_user = User.objects.create_superuser("ga-admin", password=PASSWORD)
        client = Client()
        client.force_login(admin_user)
        self.assertEqual(client.get(reverse("planning:ga_run_detail", args=[trip.pk, run.pk])).status_code, 404)
        self.assertEqual(client.get(reverse("planning:ga_runs", args=[trip.pk])).status_code, 404)


class SearchSnapshotTests(T2TestCase):
    """搜索输入编译：可变候选剔除已访问与当前活动。"""

    def test_searchable_excludes_visited_and_current_activity(self):
        trip = self.adopted_started_trip(order="SYN-A,SYN-B,SYN-C", rests=(), budget="80.00")
        self.assertEqual(trip.status, "in_progress")
        first = self.report(
            trip, "s-a", current="12:00", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="12:00", result="completed",
        )
        self.assertEqual(first.status_code, 302)
        second = self.report(
            trip, "s-b", current="13:00", place_code="SYN-B",
            arrive="12:30", visit_start="12:30", estimated_leave="14:00",
        )
        self.assertEqual(second.status_code, 302)
        trip.refresh_from_db()
        searchable = search_services.searchable_ids(trip, trip.current_condition)
        self.assertNotIn("SYN-A", searchable)
        self.assertNotIn("SYN-B", searchable)
        self.assertIn("SYN-C", searchable)

    def test_snapshot_key_tracks_catalog_revision(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        search_input, snapshot = search_services.compile_search_input(
            trip=trip, condition=trip.current_condition, mode="initial"
        )
        self.assertEqual(snapshot.catalog_revision, CatalogState.current())
        self.assertEqual(search_input.snapshot_key, search_input.computed_snapshot_key())
