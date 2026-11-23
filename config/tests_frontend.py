"""展示层回归：首页/指南/工作台/候选/比较的文案、用户单位、折叠详情与等待反馈。

只验证展示层事实（模板渲染与只读上下文），不触碰任何业务语义。
"""

from __future__ import annotations

import re
from pathlib import Path

from django.test import Client, TestCase
from django.urls import reverse

from planning.models import Place, SearchRun
from planning.testutils import import_catalog, make_users, ready_trip, seed_candidates

ROOT = Path(__file__).resolve().parents[1]

#: 与新现状矛盾的旧占位文案，一律不允许再出现在页面里
STALE_COPY = (
    "尚未开放的功能",
    "地图功能尚未开放",
    "地图仍未接入",
    "系统内 AI 与地图尚未接入",
    "暂不能把路线公开给他人",
    "暂不能通过聊天描述需求",
    "路线暂不显示在地图上",
)

#: 节点内部编号（不含数据集编号 SYN-DS-T0/1.0.0）
NODE_CODE_RE = re.compile(r"SYN-(?:O0|[A-E])(?![A-Za-z0-9])")


def visible_text(html: str) -> str:
    """去掉标签与 <details> 折叠块后的可见文本（用于「技术信息不进主视图」断言）。"""

    without_details = re.sub(r"<details\b.*?</details>", " ", html, flags=re.S | re.I)
    without_script = re.sub(r"<script\b.*?</script>", " ", without_details, flags=re.S | re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", without_script))


class FrontendCopyTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_home_has_entries_and_no_stale_copy(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf8")
        for target in ("planning:assistant", "catalog:place_list", "guide"):
            self.assertIn(f'href="{reverse(target)}"', body)
        for token in STALE_COPY:
            self.assertNotIn(token, body, token)

    def test_home_states_ai_share_and_map_truthfully(self):
        body = self.client.get(reverse("home")).content.decode("utf8")
        self.assertIn(reverse("planning:assistant"), body)
        self.assertIn(reverse("sharing:public_list"), body)
        self.assertIn(reverse("catalog:place_list") + "#sources", body)
        for token in STALE_COPY:
            self.assertNotIn(token, body)

    def test_home_offers_search_and_planning(self):
        body = self.client.get(reverse("home")).content.decode("utf8")
        self.assertIn('role="search"', body)
        self.assertIn('name="q"', body)
        self.assertIn(f'action="{reverse("catalog:place_list")}"', body)
        self.assertIn(reverse("planning:assistant"), body)

    def test_guest_nav_offers_guide_and_login(self):
        body = self.client.get(reverse("home")).content.decode("utf8")
        self.assertIn(reverse("guide"), body)
        self.assertIn(reverse("accounts:login"), body)

    def test_guide_is_public_and_has_the_copyable_example(self):
        response = self.client.get(reverse("guide"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf8")
        self.assertIn(reverse("planning:assistant"), body)
        self.assertIn(reverse("planning:trip_list"), body)
        self.assertEqual(body.count('class="step-number"'), 3)
        self.assertIn("游览和支出记录按需填写", body)

    def test_guide_warns_that_generation_is_not_adoption(self):
        body = self.client.get(reverse("guide")).content.decode("utf8")
        self.assertIn("核对条件后生成路线", body)
        self.assertIn("使用这条路线", body)
        self.assertIn("预览后选择新路线", body)


class WorkbenchDisplayTests(TestCase):
    """工作台展示层：步骤提示、锚点、折叠技术详情、用户单位。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)
        self.client = Client()
        self.client.force_login(self.alice)
        self.trip = ready_trip(self.client, self.alice, order="SYN-A,SYN-B", rests=())
        self.url = reverse("planning:trip_detail", args=[self.trip.pk])

    def test_workbench_guides_the_next_step_with_anchors(self):
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("下一步", body)
        self.assertIn("next-step", body)
        for anchor in ("#conditions", "#timeline", "#generate", "#map", "#tech"):
            self.assertIn(f'href="{anchor}"', body, anchor)

    def test_algorithm_params_are_collapsed(self):
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("算法参数（一般无需调整）", body)
        self.assertIn("使用默认参数生成", body)
        # 默认参数输入仍在页面里（可访问、可审计），只是被折进 details
        details = re.search(r"<details class=\"tech\">\s*<summary>算法参数.*?</details>", body, re.S)
        self.assertIsNotNone(details, "算法参数没有折进 details")
        self.assertIn('name="population"', details.group(0))

    def test_revision_and_snapshot_live_in_technical_details(self):
        body = self.client.get(self.url).content.decode("utf8")
        text = visible_text(body)
        self.assertNotIn("资料修订号", text)
        self.assertIn("技术详情：生成记录、计划版本与修订号", body)
        self.assertIn("资料修订号", body)

    def test_visible_units_are_names_hours_minutes_and_yuan(self):
        body = self.client.get(self.url).content.decode("utf8")
        text = visible_text(body)
        self.assertNotRegex(text, NODE_CODE_RE, "主视图仍显示节点内部编号")
        self.assertIn("09:45", text)  # 默认出发时刻用 HH:MM
        self.assertRegex(text, r"\d+\.\d{2} 元")

    def test_generation_forms_carry_waiting_feedback(self):
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("data-busy-form", body)
        self.assertIn("app.js", body)
        self.assertIn("正在生成方案", body)
        # 提交控件不得预先禁用，也不得丢掉 name/value
        ga_form = re.search(
            r'<form[^>]*action="[^"]*ga-search[^"]*".*?</form>', body, re.S
        ).group(0)
        self.assertNotIn("disabled", ga_form)
        self.assertIn('type="submit"', ga_form)
        for field in ("expected_revision", "request_key", "population"):
            self.assertIn(f'name="{field}"', ga_form, field)

    def test_app_js_defers_disabling_until_after_submit(self):
        source = (ROOT / "static/app.js").read_text(encoding="utf8")
        self.assertIn("setTimeout", source)
        self.assertIn("data-busy-disabled", source)
        # 不能在 submit 处理里同步禁用提交控件
        self.assertNotRegex(source, r"addEventListener\('submit'[\s\S]{0,400}button\.disabled = true;")

    def test_candidates_page_guides_and_uses_names(self):
        body = self.client.get(reverse("planning:candidates")).content.decode("utf8")
        self.assertIn("我的收藏", body)
        self.assertIn("收藏", body)
        self.assertNotIn("设为必去", visible_text(body))
        text = visible_text(body)
        self.assertNotRegex(text, NODE_CODE_RE, "候选页主视图仍显示节点内部编号")

    def test_empty_candidate_list_points_at_the_example(self):
        self.client.post(reverse("planning:candidates"), {"action": "remove", "place_code": "SYN-A"})
        for code in ("SYN-B", "SYN-C", "SYN-D", "SYN-E"):
            self.client.post(reverse("planning:candidates"), {"action": "remove", "place_code": code})
        body = self.client.get(reverse("planning:candidates")).content.decode("utf8")
        self.assertIn("还没有收藏景点", body)
        self.assertIn(reverse("catalog:place_list"), body)
        self.assertIn(reverse("planning:trip_list"), body)

    def test_trip_list_points_at_creating_a_trip(self):
        body = self.client.get(reverse("planning:trip_list")).content.decode("utf8")
        self.assertIn(f'href="{reverse("planning:assistant")}"', body)
        self.assertIn("开始规划", body)

    def test_compare_page_shows_names_and_keeps_codes_in_details(self):
        preview = self.trip.previews.order_by("-pk").first()
        body = self.client.get(
            reverse("planning:compare", args=[self.trip.pk, preview.pk])
        ).content.decode("utf8")
        self.assertIn("确认采用该预览", body)
        text = visible_text(body)
        self.assertNotRegex(text, NODE_CODE_RE, "比较页主视图仍显示节点内部编号")
        self.assertIn("技术详情：内部编码顺序", body)

    def test_result_block_shows_minutes_and_hides_seconds(self):
        body = self.client.get(self.url).content.decode("utf8")
        text = visible_text(body)
        self.assertIn("时长", text)
        self.assertNotIn("秒", text, "主视图仍出现秒")
        self.assertIn("技术详情：时间线的内部编号与精确秒数", body)

    def test_map_block_explains_visible_load_and_no_real_route(self):
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("地图进入视口时自动加载", body)
        self.assertIn("data-map-retry", body)
        self.assertIn("data-map-canvas hidden", body)
        self.assertIn("data-map-sources", body)
        self.assertIn("OpenStreetMap", body)
        self.assertNotIn("地图功能尚未开放", body)


class ExecutionDisplayTests(TestCase):
    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)
        self.client = Client()
        self.client.force_login(self.alice)
        self.trip = ready_trip(self.client, self.alice, order="SYN-A", rests=())

    def test_execution_page_before_start_points_back_to_workbench(self):
        body = self.client.get(
            reverse("execution:detail", args=[self.trip.pk])
        ).content.decode("utf8")
        self.assertIn("未开始", body)
        self.assertIn(reverse("planning:guided_result", args=[self.trip.pk]), body)
        self.assertNotIn(f'action="{reverse("execution:start", args=[self.trip.pk])}"', body)


class ExecutionNamingTests(TestCase):
    """执行页与共享结果块必须显示景点名（第28轮）。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)
        self.client = Client()
        self.client.force_login(self.alice)
        self.trip = ready_trip(self.client, self.alice, order="SYN-A,SYN-B", rests=())
        preview = self.trip.previews.order_by("-pk").first()
        self.client.post(
            reverse("planning:adopt", args=[self.trip.pk]),
            {
                "preview_id": str(preview.pk),
                "expected_revision": str(self.trip.revision),
                "request_key": "naming-adopt",
            },
        )
        self.trip.refresh_from_db()
        self.client.post(
            reverse("execution:start", args=[self.trip.pk]),
            {"expected_revision": str(self.trip.revision), "request_key": "naming-start"},
        )
        self.trip.refresh_from_db()

    def test_execution_context_provides_the_shared_name_map(self):
        response = self.client.get(reverse("execution:detail", args=[self.trip.pk]))
        self.assertEqual(response.status_code, 200)
        names = response.context["place_names"]
        self.assertIn("SYN-A", names)
        self.assertEqual(names["SYN-A"], "合成甲景点")
        # 名称映射覆盖全部景点（含停用）：历史引用过的编码也要有名字
        self.assertEqual(len(names), Place.objects.count())

    def test_execution_page_shows_names_and_keeps_codes_in_details(self):
        body = self.client.get(
            reverse("execution:detail", args=[self.trip.pk])
        ).content.decode("utf8")
        text = visible_text(body)
        self.assertIn("合成甲景点", text)
        self.assertIn("合成乙景点", text)
        self.assertNotRegex(text, NODE_CODE_RE, "执行页主视图仍显示节点内部编号")
        self.assertIn('data-stop-code="SYN-A"', body)
        self.assertIn('data-stop-code="SYN-B"', body)

    def test_shared_result_block_uses_names_on_execution_page(self):
        response = self.client.get(reverse("execution:detail", args=[self.trip.pk]))
        body = response.content.decode("utf8")
        self.assertIsNotNone(response.context["remaining_result"])
        self.assertIn("当天路线", body)
        self.assertIn("合成甲景点", body)
        self.assertNotRegex(visible_text(body), NODE_CODE_RE)


class RunDetailDisplayTests(TestCase):
    """生成结果页主视图先给结论与下一步；原始参数/计数/版本/逐代/重放折进技术详情（第28轮）。"""

    def setUp(self):
        import_catalog()
        self.alice, _bob = make_users()
        seed_candidates(self.alice)
        self.client = Client()
        self.client.force_login(self.alice)
        self.trip = ready_trip(self.client, self.alice, order="SYN-A,SYN-B", rests=())
        from planning import search_services

        params = search_services.DEFAULT_PARAMS.as_dict()
        self.client.post(
            reverse("planning:ga_search", args=[self.trip.pk]),
            {"expected_revision": str(self.trip.revision), "request_key": "run-detail-ga", **params},
        )
        self.trip.refresh_from_db()
        self.run = self.trip.search_runs.order_by("-pk").first()
        self.url = reverse("planning:ga_run_detail", args=[self.trip.pk, self.run.pk])
        # 先取一次页面把生成成功的 flash 消息消费掉，后续断言针对页面本身而不是提示条
        self.client.get(self.url)

    def test_main_view_prioritises_conclusion_and_next_step(self):
        body = self.client.get(self.url).content.decode("utf8")
        text = visible_text(body)
        for token in ("这一轮的结论", "景点顺序", "交通合计", "预算偏差", "是否找到可行方案"):
            self.assertIn(token, text, token)
        self.assertIn("进入比较与采用", body)
        self.assertIn("分钟", text)  # 交通用用户单位
        # 预算偏差用元；核算不完整时如实显示「未知」，不写 0
        self.assertRegex(text, r"预算偏差\s*(未知|\d+\.\d{2} 元)")

    def test_raw_parameters_counts_versions_are_folded_away(self):
        body = self.client.get(self.url).content.decode("utf8")
        text = visible_text(body)
        for token in ("快照指纹", "随机种子", "评价提交", "缓存命中", "行程修订号", "算法版本"):
            self.assertNotIn(token, text, f"主视图仍平铺 {token}")
        self.assertNotRegex(text, NODE_CODE_RE, "主视图仍显示节点内部编号")

    def test_technical_details_keep_everything_accessible(self):
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("技术详情：原始参数、计数、版本、每一代摘要与可重放依据", body)
        self.assertIn("技术详情：结论码、停止原因与原始口径", body)
        for token in ("快照指纹", "随机种子", "评价提交", "逐代摘要", "按原种子与参数重放", "实际引用的版本"):
            self.assertIn(token, body, token)

    def test_replay_form_semantics_are_preserved(self):
        body = self.client.get(self.url).content.decode("utf8")
        form = re.search(
            r'<form[^>]*action="[^"]*replay[^"]*"[^>]*>(.*?)</form>', body, re.S
        )
        self.assertIsNotNone(form, "重放表单不见了")
        self.assertIn("csrfmiddlewaretoken", form.group(1))
        self.assertIn("按原种子与参数重放", form.group(1))
        self.assertIn(reverse("planning:ga_run_replay", args=[self.trip.pk, self.run.pk]), body)

    def test_legacy_run_without_replay_basis_still_states_the_limit(self):
        SearchRun.objects.filter(pk=self.run.pk).update(input_snapshot={})
        body = self.client.get(self.url).content.decode("utf8")
        self.assertIn("历史依据缺失，无法重放", body)

    def test_unit_filters_keep_unknown_and_zero_distinct(self):
        from planning.templatetags.ui import cents, minutes

        self.assertEqual(cents(None), "未知")
        self.assertEqual(cents(""), "未知")
        self.assertEqual(cents(0), "0.00 元")
        self.assertEqual(cents(3000), "30.00 元")
        self.assertEqual(minutes(None), "—")
        self.assertEqual(minutes(0), "0 分钟")
        self.assertEqual(minutes(44), "不到 1 分钟")
        self.assertEqual(minutes(2700), "45 分钟")

    def test_refactored_settings_and_ai_pages_hide_raw_jargon_in_visible_text(self):
        from planning.models import AiCall

        batch = self.trip.ai_batches.create(
            owner=self.alice,
            condition_version=self.trip.current_condition,
            kind="initial",
            status="succeeded",
            attempts=1,
            calculations=1,
            model_id="deepseek-flash",
            prompt_version="t4-1.0.0",
            snapshot_key="snap-abc123456789",
            trip_revision=self.trip.revision,
            catalog_revision=2,
            request_key="frontend-audit-batch",
            candidates=[
                {
                    "attempt": 1,
                    "status": "ok",
                    "source": "mock",
                    "order": ["SYN-A", "SYN-B"],
                    "reason": "顺路安排",
                    "verdict": {
                        "formally_passed": True,
                        "fully_calculable": True,
                        "interest_score": 2,
                        "planned_count": 2,
                        "drive_seconds": 1500,
                        "conflict_messages": [],
                    },
                }
            ],
        )
        AiCall.objects.create(
            batch=batch,
            stage="candidate",
            attempt_no=1,
            model_id="deepseek-flash",
            prompt_version="t4-1.0.0",
            usage={"prompt_tokens": 120, "cached_tokens": 0, "completion_tokens": 40, "known": True},
            estimated_micros=600000,
            settled_micros=500000,
            cost_basis="estimate",
            status="ok",
            source="mock",
        )
        batch_html = self.client.get(reverse("planning:ai_batch_detail", args=[self.trip.pk, batch.pk])).content.decode("utf8")
        batch_visible = visible_text(batch_html)
        for hidden_token in ("微元", "prompt_tokens", "snap-abc123456789", "t4-1.0.0"):
            self.assertNotIn(hidden_token, batch_visible)
        self.assertIn("约 0.50 元", batch_visible)
        self.assertIn("合成甲景点", batch_visible)
        self.assertIn("技术明细：模型版本、微元用量与接口明细", batch_html)

        # AI 条件建议页：主视图用元、中文名，原始字段在技术明细中
        patch = self.trip.condition_patches.create(
            owner=self.alice,
            batch=batch,
            base_condition_version=self.trip.current_condition,
            patch={"budget_cents": 8000},
            diff_rows=[{"label": "单人门票预算（分）", "before": "5000", "after": "8000", "cleared": False}],
            questions=[],
            reply="预算已调整。",
        )
        patch_html = self.client.get(reverse("planning:ai_patch_detail", args=[self.trip.pk, patch.pk])).content.decode("utf8")
        patch_visible = visible_text(patch_html)
        self.assertIn("50.00 元", patch_visible)
        self.assertIn("80.00 元", patch_visible)
        self.assertNotIn("（分）", patch_visible)
        self.assertIn("技术明细：原始字段与内部取值", patch_html)

        # 执行页更正面板与补录页无生硬占位文案
        self.trip.refresh_from_db()
        preview = self.trip.previews.order_by("-pk").first()
        self.client.post(
            reverse("planning:adopt", args=[self.trip.pk]),
            {"preview_id": str(preview.pk), "expected_revision": str(self.trip.revision), "request_key": "fe-adopt"},
        )
        self.trip.refresh_from_db()
        self.client.post(
            reverse("execution:start", args=[self.trip.pk]),
            {"expected_revision": str(self.trip.revision), "request_key": "fe-start"},
        )
        self.trip.refresh_from_db()
        self.client.post(
            reverse("execution:report", args=[self.trip.pk]),
            {
                "expected_revision": str(self.trip.revision),
                "request_key": "fe-rep",
                "current": "12:30",
                "place_code": "SYN-A",
                "arrive": "10:00",
                "leave": "12:00",
                "result": "completed",
                "payment_yuan": "30.00",
            },
        )
        self.trip.refresh_from_db()
        visit = self.trip.visits.get(place__code="SYN-A")
        self.client.post(
            reverse("execution:correct", args=[self.trip.pk]),
            {
                "expected_revision": str(self.trip.revision),
                "request_key": "fe-corr",
                "target": "visit",
                "target_id": str(visit.pk),
                "field": "leave_sod",
                "new_value": "12:15",
                "reason": "修正离开时间",
            },
        )
        exec_html = self.client.get(reverse("execution:detail", args=[self.trip.pk])).content.decode("utf8")
        exec_visible = visible_text(exec_html)
        for jargon in ("arrive_sod", "amount_known", "visit#", "填 是/否", "（不涉及）", "（未确认）"):
            self.assertNotIn(jargon, exec_visible)
        self.assertIn("游览记录", exec_html)
        self.assertIn("已付门票", exec_html)
        self.assertIn("离开时间", exec_html)

    def test_catalog_diff_friendly_filters(self):
        from planning.templatetags.ui import friendly_condition_label, friendly_condition_value, friendly_target

        self.assertEqual(friendly_condition_label("开放窗口（当日秒）"), "开放时间")
        self.assertEqual(friendly_condition_label("最晚入园（秒）"), "最晚入园")
        self.assertEqual(friendly_condition_label("完整游览（秒）"), "参考游玩时长")
        self.assertEqual(friendly_condition_label("路段耗时（秒）"), "驾车耗时")
        self.assertEqual(friendly_condition_value("32400-64800", "开放窗口（当日秒）"), "09:00–18:00")
        self.assertEqual(friendly_condition_value("61200", "最晚入园（秒）"), "17:00")
        self.assertEqual(friendly_condition_value("True", "要求预约"), "是")
        self.assertEqual(friendly_condition_value("known", "票价状态"), "已核实")
        self.assertEqual(
            friendly_target("SYN-O0 → SYN-A", {"SYN-O0": "合成起点·零号", "SYN-A": "合成甲景点"}),
            "合成起点·零号 → 合成甲景点",
        )
