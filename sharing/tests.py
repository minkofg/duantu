"""T5 分享/评论/审核/统计测试（临时库 + 屏蔽真实配置）。"""

from __future__ import annotations

import json
import re

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from catalog.models import CatalogState, Place, PlaceVersion
from planning import request_log, stats_services
from planning.models import GenerationOutcome, GenerationRequest, GenerationSource, PlanMode, Trip
from planning.testutils import PASSWORD, T2TestCase, confirm, create_preview, save_draft
from sharing import services
from sharing.models import (
    CommentStatus,
    PublicRoute,
    PublicRouteComment,
    PublicRouteVersion,
    PublicStatus,
    ReviewAction,
    ReviewLog,
)
from sharing.projection import FORBIDDEN_FIELDS, projection_is_safe


def add_new_place_version(code: str) -> PlaceVersion:
    """按最新版本派生一个新资料版本（模拟公共资料更新）。"""

    place = Place.objects.get(code=code)
    version = place.latest_version()
    values = {
        field.name: getattr(version, field.name)
        for field in PlaceVersion._meta.fields
        if field.name not in {"id", "created_at", "version_no"}
    }
    values.update(version_no=version.version_no + 1, ticket_cents=(version.ticket_cents or 0) + 1)
    return PlaceVersion.objects.create(**values)


class SharingBase(T2TestCase):
    def admin_user(self):
        return User.objects.get(username="alice")

    def plan_params(self):
        from planning import search_services

        return search_services.parse_params(
            {"seed": "7", "population": "16", "max_generations": "2", "max_submissions": "60"}
        )

    def publish_trip(self, trip=None, *, key="pub-1", title="公开路线", summary="介绍"):
        trip = trip or self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        result, _ = services.publish_route(
            user=self.alice,
            trip=trip,
            expected_revision=trip.revision,
            request_key=key,
            title=title,
            summary=summary,
            confirmed_fields=["fields", "review"],
        )
        return trip, result

    def route_of(self, trip):
        return PublicRoute.objects.filter(source_trip=trip).order_by("-pk").first()


class PublishTests(SharingBase):
    def test_failed_review_cannot_publish(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        # 把预算压到 0：重新核算不可能通过
        self.confirm(trip, budget="0.00", rests=())
        trip.refresh_from_db()
        with self.assertRaises(Exception):
            services.publish_route(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                request_key="pub-fail", title="不该发布", summary="",
            )
        self.assertFalse(PublicRoute.objects.filter(source_trip=trip).exists(), "失败却生成了公开版本")

    def test_publish_preview_shows_fields_and_blocks(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        page = self.client.get(reverse("sharing:publish_preview", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("将要公开的字段", html)
        self.assertIn("景点顺序", html)

    def test_execution_shows_publish_preview_when_remaining_route_is_infeasible(self):
        trip = self.adopted_started_trip(rests=())
        self.assertEqual(self.report(trip, current="17:50").status_code, 302)
        execution_page = self.client.get(reverse("execution:detail", args=[trip.pk]))
        self.assertFalse(execution_page.context["plan_status"]["current_formally_passed"])
        preview_url = reverse("sharing:publish_preview", args=[trip.pk])
        self.assertContains(execution_page, preview_url)
        preview = self.client.get(preview_url)
        self.assertEqual(preview.context["blockers"], [])
        self.assertEqual(preview.context["plan"].pk, trip.adopted_plan_id)
        response = self.client.post(reverse("sharing:publish", args=[trip.pk]), {
            "expected_revision": preview.context["trip"].revision,
            "request_key": preview.context["request_key"],
            "plan_id": preview.context["plan"].pk,
            "title": "分享已采用的路线",
            "confirmed_field": ["fields", "review"],
        })
        self.assertEqual(response.status_code, 302)
        route = self.route_of(trip)
        self.assertEqual(route.source_plan_id, trip.adopted_plan_id)
        self.assertEqual(self.client.get(reverse("sharing:public_detail", args=[route.pk])).status_code, 200)

    def test_publish_creates_immutable_version_and_projection(self):
        trip, result = self.publish_trip()
        route = self.route_of(trip)
        self.assertIsNotNone(route)
        self.assertEqual(route.status, PublicStatus.PUBLISHED)
        self.assertEqual(route.versions.count(), 1)
        version = route.latest_version
        self.assertEqual(version.version_no, 1)
        self.assertEqual([item["code"] for item in version.projection["stops"]], ["SYN-A", "SYN-B"])
        self.assertEqual(projection_is_safe(version.projection), [])

    def test_remaining_plan_cannot_be_published_directly(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "pub-rem", current="12:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="12:00", result="completed", payment_yuan="30",
        )
        trip.refresh_from_db()
        params, seed = self.plan_params()
        from planning import search_services

        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="pub-rem-search",
        )
        trip.refresh_from_db()
        from planning import services as planning_services

        # 造一份「剩余」计划版本：指定它作为发布依据必须被拒绝
        remaining = planning_services.save_draft_order(
            trip=trip, expected_revision=trip.revision, order=["SYN-B"], mode=PlanMode.REMAINING
        )
        self.assertEqual(remaining.mode, PlanMode.REMAINING)
        with self.assertRaises(Exception):
            services.publishable_plan(trip, plan_id=remaining.pk)

    def test_save_remaining_as_full_draft(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "full-draft-rep", current="10:30", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", estimated_leave="12:00", payment_yuan="30",
        )
        trip.refresh_from_db()
        params, seed = self.plan_params()
        from planning import search_services

        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="full-draft-search",
        )
        trip.refresh_from_db()
        # 另存需要显式确认「另存不等于已确认」；缺确认必须拒绝，不能靠页面勾选框
        with self.assertRaises(Exception):
            services.save_remaining_as_draft(
                user=self.alice, trip=trip, expected_revision=trip.revision, request_key="full-draft-noconfirm"
            )
        result, _ = services.save_remaining_as_draft(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="full-draft",
            confirmed_fields=["conditions"],
        )
        self.assertTrue(result["ok"])
        # 另存为**本人新的未开始行程**：执行中的源行程不能独立改日期与起点
        copied = Trip.objects.get(pk=result["trip_id"])
        self.assertNotEqual(copied.pk, trip.pk)
        self.assertEqual(copied.status, "not_started")
        self.assertIsNone(copied.current_condition_id)
        self.assertIsNone(copied.adopted_plan_id)
        self.assertFalse(copied.plans.exists(), "另存不该直接生成计划")
        self.assertFalse(copied.visits.exists())
        self.assertEqual(result["source_trip_id"], trip.pk)
        self.assertTrue(result["reference_order"])
        # 源行程与事实完全不动
        source_revision = trip.revision
        source_plans = trip.plans.count()
        trip.refresh_from_db()
        self.assertEqual(trip.status, "in_progress")
        self.assertEqual(trip.revision, source_revision)
        self.assertEqual(trip.plans.count(), source_plans)

    def test_private_edit_does_not_touch_public_copy(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        before = json.dumps(route.latest_version.projection, sort_keys=True)
        # 私人侧改动：改标题与手工顺序
        trip.refresh_from_db()
        self.client.post(
            reverse("planning:update_basics", args=[trip.pk]),
            {"expected_revision": trip.revision, "name": "私人改名", "trip_date": str(trip.trip_date)},
        )
        route.refresh_from_db()
        self.assertEqual(json.dumps(route.latest_version.projection, sort_keys=True), before)
        self.assertNotEqual(route.title, "私人改名")

    def test_publish_is_idempotent_and_cas_protected(self):
        trip, first = self.publish_trip(key="pub-idem")
        route = self.route_of(trip)
        trip.refresh_from_db()
        again, replayed = services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision,
            request_key="pub-idem", title="公开路线", summary="介绍", confirmed_fields=["fields", "review"],
        )
        self.assertTrue(replayed)
        self.assertEqual(again["route_id"], first["route_id"])
        self.assertEqual(PublicRoute.objects.filter(source_trip=trip).count(), 1)

    def test_save_full_draft_via_http_requires_confirmation(self):
        trip = self.adopted_started_trip(rests=())
        trip.refresh_from_db()
        response = self.client.post(
            reverse("sharing:save_full_draft", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "sfd-http"},
        )
        self.assertEqual(response.status_code, 400)
        trip.refresh_from_db()
        response = self.client.post(
            reverse("sharing:save_full_draft", args=[trip.pk]),
            {
                "expected_revision": trip.revision,
                "request_key": "sfd-http",
                "confirmed_field": ["conditions"],
            },
        )
        self.assertEqual(response.status_code, 302)
        new_trip = Trip.objects.filter(owner=self.alice).exclude(pk=trip.pk).latest("pk")
        self.assertEqual(new_trip.status, "not_started")
        self.assertFalse(new_trip.plans.exists(), "另存不该直接生成计划")
        trip.refresh_from_db()
        self.assertEqual(trip.status, "in_progress")

    def test_update_plan_requires_confirmation_and_new_version(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        trip.refresh_from_db()
        initial = trip.plans.filter(mode=PlanMode.INITIAL, kind="draft").order_by("-version_no").first()
        # 缺确认项（只给 plan、不给 fields/review）必须被服务端拒绝
        with self.assertRaises(Exception):
            services.update_public_route(
                user=self.alice, route=route, expected_revision=route.revision,
                request_key="upd-noconfirm", confirmed_fields=["plan"], plan_id=initial.pk,
            )
        with self.assertRaises(Exception):
            services.update_public_route(
                user=self.alice, route=route, expected_revision=route.revision,
                request_key="upd-noconfirm2", confirmed_fields=[], plan_id=initial.pk,
            )
        result, _ = services.update_public_route(
            user=self.alice, route=route, expected_revision=route.revision,
            request_key="upd-1", confirmed_fields=["plan", "fields", "review"], title="新标题",
        )
        self.assertTrue(result["plan_updated"])
        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 2)
        self.assertEqual(route.latest_version.version_no, 2)
        self.assertEqual(route.title, "新标题")


class PublicDisplayTests(SharingBase):
    """公开页展示口径（第28轮）：金额用元、顺序先显示景点名，编码与资料溯源进技术详情。"""

    @staticmethod
    def visible_text(html: str) -> str:
        without_details = re.sub(r"<details\b.*?</details>", " ", html, flags=re.S | re.I)
        without_script = re.sub(r"<script\b.*?</script>", " ", without_details, flags=re.S | re.I)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", without_script))

    def test_public_detail_uses_yuan_and_names(self):
        trip, result = self.publish_trip()
        route = PublicRoute.objects.get(pk=result["route_id"])
        body = self.client.get(reverse("sharing:public_detail", args=[route.pk])).content.decode("utf-8")
        text = self.visible_text(body)
        self.assertIn("标准门票合计", text)
        self.assertNotIn("（分）", text, "公开页主视图仍用「分」")
        self.assertIn("30.00 元", text, "标准门票合计没有按元显示")
        self.assertNotIn("3000", text, "公开页主视图仍出现原始分")
        self.assertIn("合成甲景点", text)
        self.assertNotRegex(text, r"SYN-[A-E](?![A-Za-z0-9])", "公开页主视图仍显示景点编码")
        # 编码与资料溯源仍在技术详情里可查
        self.assertIn("技术详情：景点编码、资料版本与来源", body)

    def test_publish_preview_uses_yuan_and_names(self):
        trip, _result = self.publish_trip()
        body = self.client.get(
            reverse("sharing:publish_preview", args=[trip.pk])
        ).content.decode("utf-8")
        text = self.visible_text(body)
        self.assertIn("标准门票合计", text)
        self.assertNotIn("（分）", text, "发布预览仍用「分」")
        self.assertIn("30.00 元", text)
        self.assertIn("合成甲景点", text)
        self.assertNotRegex(text, r"SYN-[A-E](?![A-Za-z0-9])")
        # 确认勾选字段与后端校验入口保持不变
        self.assertIn('name="confirmed_field"', body)
        self.assertIn(reverse("sharing:publish", args=[trip.pk]), body)

    def test_unknown_amounts_render_as_unknown_not_zero(self):
        """未知金额显示「未知」而不是 0；公开版本的不可变保护仍然生效。"""

        from planning.templatetags.ui import cents

        self.assertEqual(cents(None), "未知")
        self.assertEqual(cents(""), "未知")
        self.assertEqual(cents(0), "0.00 元")
        trip, result = self.publish_trip()
        route = PublicRoute.objects.get(pk=result["route_id"])
        version = route.latest_version
        # 公开版本一经发布不可修改（这里顺带确认守卫没有被绕过）
        with self.assertRaises(ValidationError):
            PublicRouteVersion.objects.filter(pk=version.pk).update(projection={})


class PrivacySentinelTests(SharingBase):
    def test_no_private_field_leaks_into_public_pages_or_copy(self):
        trip = self.adopted_started_trip(rests=())
        # 哨兵金额用 77 元：公开的标准门票合计本身就是 30 元（SYN-A 30 + SYN-B 0），
        # 第27轮起公开页按用户单位显示「30.00 元」，用 30 元当哨兵会与合法公开值撞车、
        # 无法再区分「私有实付泄露」。77 元既不是任何公开字段的值，也仍然能证明实付不外泄。
        self.report(
            trip, "sentinel-report", current="12:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="11:00", result="completed", payment_yuan="77",
        )
        trip.refresh_from_db()
        params, seed = self.plan_params()
        from planning import search_services

        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="sentinel-search",
        )
        trip.refresh_from_db()
        # 造一份可发布的初始计划：用草稿另存
        self.save_draft(trip, "SYN-A,SYN-B")
        trip.refresh_from_db()
        result, _ = services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision,
            request_key="sentinel-pub", title="隐私哨兵", summary="", confirmed_fields=["fields", "review"],
        )
        route = PublicRoute.objects.get(pk=result["route_id"])
        projection_text = json.dumps(route.latest_version.projection, ensure_ascii=False)
        for forbidden in FORBIDDEN_FIELDS:
            self.assertNotIn(forbidden, projection_text, f"投影泄露了 {forbidden}")

        detail = self.client.get(reverse("sharing:public_detail", args=[route.pk]))
        html = detail.content.decode("utf-8")
        for token in ("77.00", "11:00", "12:00:00", "reported", "payment", "actual"):
            self.assertNotIn(token, html, f"公开详情泄露了 {token}")

        listing = self.client.get(reverse("sharing:public_list"))
        self.assertNotIn("SYN-O0", listing.content.decode("utf-8"))

    def test_copy_does_not_inherit_private_state(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        result, _ = services.copy_public_route(user=self.bob, route=route, request_key="copy-1")
        copied = Trip.objects.get(pk=result["trip_id"])
        self.assertEqual(copied.status, "not_started")
        self.assertIsNone(copied.adopted_plan_id)
        self.assertEqual(copied.owner_id, self.bob.pk)
        self.assertFalse(copied.visits.exists())


class CopyTests(SharingBase):
    def test_copy_uses_latest_catalog_and_reports_disabled(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        place = Place.objects.get(code="SYN-B")
        place.is_enabled = False
        place.save(update_fields=["is_enabled"])
        result, _ = services.copy_public_route(user=self.bob, route=route, request_key="copy-disabled")
        self.assertIn("SYN-B", result["missing_or_disabled"])
        copied = Trip.objects.get(pk=result["trip_id"])
        self.assertEqual(copied.reference_order, ["SYN-A", "SYN-B"])
        self.assertEqual(copied.status, "not_started")
        self.assertFalse(copied.plans.exists(), "复制不该生成已确认计划")

    def test_source_deletion_does_not_break_the_copy(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        result, _ = services.copy_public_route(user=self.bob, route=route, request_key="copy-independent")
        copied = Trip.objects.get(pk=result["trip_id"])
        # 撤回并删除公开副本
        services.withdraw_route(user=self.alice, route=route, expected_revision=route.revision, request_key="wd-1")
        route.refresh_from_db()
        services.delete_route(user=self.alice, route=route, expected_revision=route.revision, request_key="del-1")
        copied.refresh_from_db()
        self.assertEqual(copied.reference_order, ["SYN-A", "SYN-B"], "源公开路线删除后复制草稿被破坏")
        self.assertEqual(copied.owner_id, self.bob.pk)

    def test_active_public_route_blocks_trip_deletion(self):
        trip, _ = self.publish_trip()
        trip.refresh_from_db()
        response = self.client.post(reverse("planning:delete", args=[trip.pk]), {"expected_revision": trip.revision})
        self.assertEqual(response.status_code, 409)
        route = self.route_of(trip)
        services.withdraw_route(user=self.alice, route=route, expected_revision=route.revision, request_key="wd-2")
        trip.refresh_from_db()
        response = self.client.post(reverse("planning:delete", args=[trip.pk]), {"expected_revision": trip.revision})
        self.assertEqual(response.status_code, 302)


class CommentTests(SharingBase):
    def setUp(self):
        super().setUp()
        trip, _ = self.publish_trip()
        self.route = self.route_of(trip)

    def test_author_can_edit_and_delete_own_comment(self):
        result, _ = services.add_comment(user=self.bob, route=self.route, body="很好", request_key="c-1")
        comment = PublicRouteComment.objects.get(pk=result["comment_id"])
        self.assertEqual(comment.author_id, self.bob.pk)
        edited, _ = services.edit_comment(
            user=self.bob, comment=comment, body="更新后的评论", expected_revision=comment.revision,
            request_key="c-edit",
        )
        self.assertTrue(edited["ok"])
        deleted, _ = services.delete_comment(user=self.bob, comment=comment, request_key="c-del")
        self.assertEqual(deleted["status"], CommentStatus.DELETED)

    def test_non_author_cannot_edit(self):
        result, _ = services.add_comment(user=self.bob, route=self.route, body="很好", request_key="c-2")
        comment = PublicRouteComment.objects.get(pk=result["comment_id"])
        with self.assertRaises(Exception):
            services.edit_comment(
                user=self.alice, comment=comment, body="篡改", expected_revision=comment.revision,
                request_key="c-bad",
            )

    def test_hidden_comment_cannot_be_restored_by_editing(self):
        result, _ = services.add_comment(user=self.bob, route=self.route, body="待隐藏", request_key="c-3")
        comment = PublicRouteComment.objects.get(pk=result["comment_id"])
        services.review_hide_comment(actor=self.admin_user(), comment=comment, reason="违规")
        comment.refresh_from_db()
        self.assertEqual(comment.status, CommentStatus.HIDDEN)
        edited, _ = services.edit_comment(
            user=self.bob, comment=comment, body="改一改", expected_revision=comment.revision, request_key="c-4"
        )
        self.assertEqual(edited["status"], CommentStatus.HIDDEN, "编辑把隐藏评论恢复成了公开")

    def test_invisible_route_closes_public_comments(self):
        services.withdraw_route(user=self.alice, route=self.route, expected_revision=self.route.revision, request_key="wd-3")
        self.route.refresh_from_db()
        with self.assertRaises(Exception):
            services.route_comments(self.route)
        # 本人评论管理仍可查询
        self.assertEqual(PublicRouteComment.objects.filter(author=self.bob).count(), 0)

    def test_guest_and_csrf_are_rejected(self):
        guest = Client()
        response = guest.post(reverse("sharing:add_comment", args=[self.route.pk]), {"body": "游客"})
        self.assertEqual(response.status_code, 302)  # 跳登录

        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.bob)
        response = strict.post(reverse("sharing:add_comment", args=[self.route.pk]), {"body": "无令牌"})
        self.assertEqual(response.status_code, 403)

    def test_user_html_is_escaped_not_rendered(self):
        services.add_comment(
            user=self.bob, route=self.route, body="<script>alert(1)</script>", request_key="c-xss"
        )
        page = self.client.get(reverse("sharing:public_detail", args=[self.route.pk]))
        html = page.content.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)


class ReviewTests(SharingBase):
    def test_admin_detail_cannot_bypass_audited_moderation_actions(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        services.add_comment(user=self.bob, route=route, body="体验反馈", request_key="admin-review")
        comment = PublicRouteComment.objects.get(public_route=route)
        reviewer = User.objects.create_superuser("moderator", password=PASSWORD)
        self.client.force_login(reviewer)

        for model_name, item, action, hidden, log_action in (
            ("publicroute", route, "takedown_selected", PublicStatus.HIDDEN, ReviewAction.TAKEDOWN_ROUTE),
            ("publicroutecomment", comment, "hide_selected", CommentStatus.HIDDEN, ReviewAction.HIDE_COMMENT),
        ):
            with self.subTest(model=model_name):
                old_status = item.status
                detail_url = reverse(f"admin:sharing_{model_name}_change", args=[item.pk])
                detail = self.client.get(detail_url)
                self.assertEqual(detail.status_code, 200)
                self.assertNotIn("status", detail.context["adminform"].form.fields)
                self.assertEqual(self.client.post(detail_url, {"status": hidden}).status_code, 403)
                item.refresh_from_db()
                self.assertEqual(item.status, old_status)

                list_url = reverse(f"admin:sharing_{model_name}_changelist")
                self.assertEqual(self.client.post(list_url, {
                    "action": action, "index": "0", "_selected_action": [item.pk],
                }).status_code, 302)
                item.refresh_from_db()
                self.assertEqual(item.status, hidden)
                log = ReviewLog.objects.get(actor=reviewer, action=log_action, target_id=item.pk)
                self.assertEqual((log.before_status, log.after_status), (old_status, hidden))

    def test_admin_takedown_does_not_rewrite_content_and_logs(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        before_title = route.title
        admin = User.objects.create_superuser("reviewer", password=PASSWORD)
        result = services.review_takedown_route(actor=admin, route=route, reason="内容不合适")
        route.refresh_from_db()
        self.assertEqual(result["after"], PublicStatus.HIDDEN)
        self.assertEqual(route.title, before_title, "管理员冒写了标题")
        log = ReviewLog.objects.filter(target_type="public_route", target_id=route.pk).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.action, ReviewAction.TAKEDOWN_ROUTE)
        self.assertEqual(log.reason, "内容不合适")
        self.assertEqual(log.before_status, PublicStatus.PUBLISHED)
        self.assertEqual(log.after_status, PublicStatus.HIDDEN)

    def test_hidden_route_is_not_public(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        services.review_takedown_route(actor=self.admin_user(), route=route, reason="下架")
        response = self.client.get(reverse("sharing:public_detail", args=[route.pk]))
        self.assertEqual(response.status_code, 404)

    def test_normal_user_cannot_open_admin_stats(self):
        response = self.client.get(reverse("planning:stats_dashboard"))
        self.assertIn(response.status_code, (302, 403))

    def test_catalog_version_referenced_by_public_version_cannot_be_deleted(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        version = route.latest_version
        code = version.projection["stops"][0]["code"]
        place = Place.objects.get(code=code)
        self.assertTrue(place.is_referenced(code), "公开版本引用没有被计入引用检查")


class MetadataVersionTests(SharingBase):
    """只改标题介绍也必须生成新的不可变公开版本，公开页读最新版本。"""

    def test_metadata_only_update_adds_immutable_version(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        first = route.latest_version
        first_projection = json.dumps(first.projection, sort_keys=True)
        first_basis = json.dumps(first.basis, sort_keys=True)

        result, _ = services.update_public_route(
            user=self.alice, route=route, expected_revision=route.revision,
            request_key="meta-1", title="独立探针新标题", summary="独立探针新介绍",
        )
        self.assertFalse(result["plan_updated"])
        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 2)
        self.assertEqual(route.latest_version.version_no, 2)

        # 历史版本不被改写
        first.refresh_from_db()
        self.assertEqual(json.dumps(first.projection, sort_keys=True), first_projection)
        self.assertEqual(json.dumps(first.basis, sort_keys=True), first_basis)

        # 公开页展示新文本
        page = self.client.get(reverse("sharing:public_detail", args=[route.pk]))
        html = page.content.decode("utf-8")
        self.assertIn("独立探针新标题", html)
        self.assertIn("独立探针新介绍", html)

        # 公开计划内容原样保留，精确依据随版本保存且不出现在访客投影里
        self.assertEqual(
            [stop["code"] for stop in route.latest_version.projection["stops"]],
            [stop["code"] for stop in first.projection["stops"]],
        )
        self.assertEqual(
            route.latest_version.projection["standard_ticket_cents"],
            first.projection["standard_ticket_cents"],
        )
        self.assertTrue(route.latest_version.basis.get("used_versions"))
        self.assertNotIn("used_versions", json.dumps(route.latest_version.projection))

    def test_metadata_update_does_not_pull_private_plan_changes(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        trip.refresh_from_db()
        self.save_draft(trip, "SYN-A")  # 私人侧改顺序：不应影响公开副本
        services.update_public_route(
            user=self.alice, route=route, expected_revision=route.revision,
            request_key="meta-2", title="只改标题", summary="",
        )
        route.refresh_from_db()
        self.assertEqual(
            [stop["code"] for stop in route.latest_version.projection["stops"]], ["SYN-A", "SYN-B"]
        )


class DependencyStalenessTests(SharingBase):
    """公共资料更新后，旧计划不能直接发布/更新，必须先按最新资料重新确认与核算。"""

    def test_new_place_version_blocks_publish(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_new_place_version("SYN-A")
        trip.refresh_from_db()
        with self.assertRaises(Exception):
            services.publish_route(
                user=self.alice, trip=trip, expected_revision=trip.revision,
                request_key="stale-pub", title="不该发布", summary="",
                confirmed_fields=["fields", "review"],
            )
        self.assertFalse(PublicRoute.objects.filter(source_trip=trip).exists())

    def test_new_place_version_blocks_plan_update(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        add_new_place_version("SYN-A")
        route.refresh_from_db()
        with self.assertRaises(Exception):
            services.update_public_route(
                user=self.alice, route=route, expected_revision=route.revision,
                request_key="stale-upd", confirmed_fields=["plan", "fields", "review"],
            )
        route.refresh_from_db()
        self.assertEqual(route.versions.count(), 1)

    def test_reconfirming_after_data_change_allows_publish(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_new_place_version("SYN-A")
        trip.refresh_from_db()
        self.confirm(trip, rests=())
        trip.refresh_from_db()
        self.save_draft(trip, "SYN-A,SYN-B")
        trip.refresh_from_db()
        result, _ = services.publish_route(
            user=self.alice, trip=trip, expected_revision=trip.revision, request_key="stale-recover",
            title="重新核算后发布", summary="", confirmed_fields=["fields", "review"],
        )
        self.assertTrue(result["ok"])
        version = PublicRoute.objects.get(pk=result["route_id"]).latest_version
        self.assertTrue(version.basis["used_versions"])
        self.assertEqual(version.basis["catalog_revision"], CatalogState.current())


class ConfirmationContractTests(SharingBase):
    """确认契约由服务端强制：绕过页面直接 POST 也不会发布。"""

    def test_http_publish_requires_full_confirmation(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        trip.refresh_from_db()
        page = self.client.get(reverse("sharing:publish_preview", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertIn("将要公开的字段", page.content.decode("utf-8"))

        for key, fields in (("http-noconfirm", []), ("http-half", ["fields"])):
            data = {"expected_revision": trip.revision, "request_key": key, "title": "绕过页面", "summary": ""}
            if fields:
                data["confirmed_field"] = fields
            response = self.client.post(reverse("sharing:publish", args=[trip.pk]), data)
            self.assertEqual(response.status_code, 400)
            self.assertFalse(PublicRoute.objects.filter(source_trip=trip).exists())

        response = self.client.post(
            reverse("sharing:publish", args=[trip.pk]),
            {
                "expected_revision": trip.revision,
                "request_key": "http-ok",
                "title": "完整确认",
                "summary": "",
                "confirmed_field": ["fields", "review"],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PublicRoute.objects.filter(source_trip=trip).count(), 1)

    def test_publish_preview_shows_blockers_instead_of_projection(self):
        trip = self.ready_trip(order="SYN-A,SYN-B", rests=())
        add_new_place_version("SYN-A")
        trip.refresh_from_db()
        page = self.client.get(reverse("sharing:publish_preview", args=[trip.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("当前不能发布", html)
        self.assertIn("公共资料修订号已变化", html)
        self.assertNotIn("景点顺序", html)


class CopyFlowTests(SharingBase):
    """复制后新用户要能真正走通：看到参考顺序、选自己条件、建立草稿并重新核算。"""

    def test_new_user_can_complete_the_flow_after_copying(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        bob = Client()
        bob.force_login(self.bob)

        response = bob.post(reverse("sharing:copy_route", args=[route.pk]), {"request_key": "copy-flow"})
        self.assertEqual(response.status_code, 302)
        copied = Trip.objects.filter(owner=self.bob).latest("pk")
        self.assertEqual(copied.status, "not_started")
        self.assertEqual(copied.reference_order, ["SYN-A", "SYN-B"])
        self.assertFalse(copied.plans.exists(), "复制不该生成已确认计划")
        self.assertIsNone(copied.adopted_plan_id)
        self.assertFalse(copied.visits.exists())

        # 落地页：参考顺序、可用状态、下一步
        page = bob.get(reverse("sharing:copy_result", args=[copied.pk]))
        html = page.content.decode("utf-8")
        for token in ("参考顺序", "SYN-A", "SYN-B", "下一步"):
            self.assertIn(token, html)

        # 工作台预填参考顺序并提示这是起点
        workbench = bob.get(reverse("planning:trip_detail", args=[copied.pk]))
        wb = workbench.content.decode("utf-8")
        self.assertIn("参考顺序", wb)
        self.assertIn("SYN-A", wb)

        # 新用户用自己的条件确认 → 保存自己的顺序 → 核算预览
        self.assertEqual(confirm(bob, copied, rests=()).status_code, 302)
        copied.refresh_from_db()
        self.assertEqual(save_draft(bob, copied, "SYN-B,SYN-A").status_code, 302)
        copied.refresh_from_db()
        self.assertEqual(create_preview(bob, copied, "SYN-B,SYN-A").status_code, 302)
        copied.refresh_from_db()
        preview = copied.previews.order_by("-created_at").first()
        self.assertIsNotNone(preview, "复制后无法生成核算预览")
        self.assertTrue(preview.used_versions, "预览没有绑定最新有效资料")
        # 仍不继承原行程的任何通过标记/执行事实
        self.assertIsNone(copied.adopted_plan_id)
        self.assertFalse(copied.visits.exists())

    def test_copy_shows_disabled_stop_everywhere(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        place = Place.objects.get(code="SYN-B")
        place.is_enabled = False
        place.save(update_fields=["is_enabled"])

        result, _ = services.copy_public_route(user=self.bob, route=route, request_key="copy-missing")
        self.assertIn("SYN-B", result["missing_or_disabled"])
        copied = Trip.objects.get(pk=result["trip_id"])
        self.assertEqual(copied.reference_order, ["SYN-A", "SYN-B"])

        self.client.force_login(self.bob)
        page = self.client.get(reverse("sharing:copy_result", args=[copied.pk]))
        self.assertIn("已停用或缺少资料", page.content.decode("utf-8"))
        workbench = self.client.get(reverse("planning:trip_detail", args=[copied.pk]))
        self.assertIn("已停用或缺少资料", workbench.content.decode("utf-8"))


class StatsTests(T2TestCase):
    def test_input_error_request_is_recorded(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from planning import search_services

        params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
        # 过期修订号：搜索层记录失败终态而不是静默通过
        response, _ = search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision - 1, params=params, seed=seed,
            request_key="stats-bad-revision",
        )
        row = GenerationRequest.objects.get(request_key="stats-bad-revision")
        self.assertNotEqual(row.status, GenerationOutcome.PROCESSING, "过期请求没有留下终态")
        self.assertNotEqual(row.status, GenerationOutcome.PASSED, "过期请求被记成了通过")
        self.assertFalse(response.get("ok"))
        self.assertEqual(GenerationRequest.objects.filter(request_key="stats-bad-revision").count(), 1)

    def test_ai_and_ga_are_one_request(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from unittest.mock import patch

        from aiadapter import AiConfig, DeepSeekClient, MockResponse, MockTransport, PriceTable
        from planning import ai_services, search_services

        body = {
            "model": "deepseek-flash",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"content": json.dumps({"order": ["SYN-A", "SYN-B"]})}}],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
                      "completion_tokens": 50, "total_tokens": 150},
        }
        client = DeepSeekClient(
            AiConfig(api_key="test-key", price_table=PriceTable(version="t", source_date="2026-10-26",
                                                                input_micros_per_million=1, output_micros_per_million=1)),
            MockTransport([MockResponse(body=body)]),
        )
        params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
        with patch.object(ai_services, "build_client", return_value=client):
            ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
                request_key="stats-ai-ga",
            )
        rows = GenerationRequest.objects.filter(request_key="stats-ai-ga")
        self.assertEqual(rows.count(), 1)
        row = rows.first()
        self.assertIsNotNone(row.ai_batch_id)
        self.assertIsNotNone(row.search_run_id)
        self.assertEqual(row.status, GenerationOutcome.PASSED)

    def test_replay_does_not_add_a_request(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from planning import search_services

        params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="stats-replay",
        )
        trip.refresh_from_db()
        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="stats-replay",
        )
        self.assertEqual(GenerationRequest.objects.filter(request_key="stats-replay").count(), 1)

    def test_same_key_other_payload_keeps_original(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from planning import search_services

        params, seed = search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})
        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed,
            request_key="stats-conflict",
        )
        trip.refresh_from_db()
        other, other_seed = search_services.parse_params({"seed": "9", "population": "16", "max_generations": "2"})
        with self.assertRaises(Exception):
            search_services.run_genetic_search(
                user=self.alice, trip=trip, expected_revision=trip.revision, params=other, seed=other_seed,
                request_key="stats-conflict",
            )
        row = GenerationRequest.objects.get(request_key="stats-conflict")
        self.assertEqual(row.status, GenerationOutcome.PASSED, "同键不同载荷覆盖了原成功记录")
        self.assertTrue((row.detail or {}).get("rejected_replays"))

    def test_zero_denominator_is_not_applicable(self):
        summary = stats_services.summarise(GenerationRequest.objects.none())
        self.assertIsNone(summary["pass_rate"])
        self.assertIn("不适用", summary["pass_rate_note"])
        self.assertEqual(summary["total"], 0)

    def test_null_amount_is_not_summed_as_zero(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        row = GenerationRequest.objects.create(
            owner=self.alice, trip=trip, mode=PlanMode.INITIAL, source=GenerationSource.MANUAL,
            status=GenerationOutcome.PASSED, request_key="stats-null", intent_digest="x",
        )
        from planning.models import AiBatch, AiBatchStatus, AiCall

        batch = AiBatch.objects.create(
            owner=self.alice, trip=trip, kind="initial", status=AiBatchStatus.SUCCEEDED,
            condition_version=trip.current_condition, trip_revision=trip.revision, request_key="stats-null-batch",
        )
        AiCall.objects.create(
            batch=batch, stage="candidate", attempt_no=1, estimated_micros=6000, settled_micros=None,
            cost_basis="reserved", status="ok", source="live",
        )
        row.ai_batch = batch
        row.save(update_fields=["ai_batch"])
        money = stats_services.summarise([row])["money"]
        self.assertEqual(money["known_estimate_micros"], 0)
        self.assertEqual(money["unknown_calls"], 1)
        self.assertEqual(money["reserved_micros"], 6000)

    def test_legacy_source_is_marked(self):
        row = GenerationRequest.objects.create(
            owner=self.alice, mode=PlanMode.INITIAL, source=GenerationSource.LEGACY,
            status=GenerationOutcome.PASSED, request_key="stats-legacy", intent_digest="y",
        )
        summary = stats_services.summarise([row])
        self.assertEqual(summary["legacy"], 1)
        self.assertIn("覆盖不完整", summary["legacy_note"])

    def test_ordinary_post_cannot_forge_experiment_source(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from planning import search_services

        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision,
            params=search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})[0],
            seed=7, request_key="stats-forge", source="experiment-hacked",
        )
        row = GenerationRequest.objects.get(request_key="stats-forge")
        self.assertEqual(row.source, GenerationSource.MANUAL, "普通入口伪造了实验来源")

    def test_admin_summary_does_not_expose_private_content(self):
        trip = self.ready_trip(order="SYN-A", rests=())
        trip.refresh_from_db()
        from planning import search_services

        search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision,
            params=search_services.parse_params({"seed": "7", "population": "16", "max_generations": "2"})[0],
            seed=7, request_key="stats-summary",
        )
        row = GenerationRequest.objects.get(request_key="stats-summary")
        lookup = stats_services.summary_lookup(row)
        blob = json.dumps(lookup, ensure_ascii=False, default=str)
        for forbidden in ("visits", "payments", "reported_current_sod", "api_key", "sk-"):
            self.assertNotIn(forbidden, blob)
