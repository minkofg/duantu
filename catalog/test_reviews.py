"""景点纯文字评价功能测试：门槛、权限、校验、幂等、乐观锁、分页与桌面/手机视口。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile
from catalog.models import (
    CatalogState,
    CoordinateStatus,
    Place,
    PlaceKind,
    PlaceReview,
    PlaceVersion,
    ReviewStatus,
    VerificationStatus,
)
from planning.models import IdempotencyRecord
from sharing import services as sharing_services
from sharing.models import ReviewAction, ReviewLog


class PlaceReviewDomainAndViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.password = "Passw0rd!2026"
        self.author = User.objects.create_user("rev-author", password=self.password)
        Profile.objects.create(user=self.author, nickname="麓山漫步者")
        self.other = User.objects.create_user("rev-other", password=self.password)
        self.blank_nick_user = User.objects.create_user("rev-blank", password=self.password)
        Profile.objects.create(user=self.blank_nick_user, nickname="   ")
        self.staff = User.objects.create_user("rev-staff", password=self.password, is_staff=True)

        self.real_place = Place.objects.create(
            code="REV-REAL-01",
            name="岳麓书院测试点",
            kind=PlaceKind.ATTRACTION,
            summary="千年学府",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
            coordinate_status=CoordinateStatus.VERIFIED,
            latitude=28.181,
            longitude=112.938,
        )
        PlaceVersion.objects.create(place=self.real_place, version_no=1)

        self.other_real = Place.objects.create(
            code="REV-REAL-02",
            name="橘子洲测试点",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        self.origin_place = Place.objects.create(
            code="REV-ORG-01",
            name="五一广场起点",
            kind=PlaceKind.ORIGIN,
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        self.pending_place = Place.objects.create(
            code="REV-PEND-01",
            name="待核实景点",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            planning_allowed=False,
            is_synthetic=False,
            verification_status=VerificationStatus.PENDING,
        )
        self.pending_flag_place = Place.objects.create(
            code="REV-PEND-02",
            name="待核实标记景点",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.PENDING,
        )
        self.synthetic_place = Place.objects.create(
            code="REV-SYN-01",
            name="合成演示景点",
            kind=PlaceKind.ATTRACTION,
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=True,
            verification_status=VerificationStatus.SYNTHETIC_FIXTURE,
        )
        self.disabled_place = Place.objects.create(
            code="REV-DIS-01",
            name="已停用真实景点",
            kind=PlaceKind.ATTRACTION,
            is_enabled=False,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )

    def _detail_url(self, place: Place) -> str:
        return reverse("catalog:place_detail", args=[place.code])

    def _add_url(self, place: Place) -> str:
        return reverse("catalog:add_review", args=[place.code])

    def _edit_url(self, place: Place, review: PlaceReview) -> str:
        return reverse("catalog:edit_review", args=[place.code, review.pk])

    def _delete_url(self, place: Place, review: PlaceReview) -> str:
        return reverse("catalog:delete_review", args=[place.code, review.pk])

    def test_gate_and_detail_placement_rules(self):
        # 真实可规划景点：未登录可见评价区并显示登录引导，位置在地图面板后、场馆来源说明前
        anon_resp = self.client.get(self._detail_url(self.real_place))
        self.assertEqual(anon_resp.status_code, 200)
        html = anon_resp.content.decode("utf-8")
        self.assertIn('id="place-reviews"', html)
        self.assertIn("暂无评价", html)
        self.assertIn("还没有景点评价。", html)
        self.assertIn("登录后可发表评价", html)
        self.assertIn("%23place-reviews", html)
        self.assertNotIn('id="place-review-body"', html)

        map_pos = html.find("data-map-panel")
        rev_pos = html.find('id="place-reviews"')
        meta_pos = html.find("venue-metadata")
        self.assertNotEqual(map_pos, -1)
        self.assertNotEqual(rev_pos, -1)
        self.assertNotEqual(meta_pos, -1)
        self.assertLess(map_pos, rev_pos)
        self.assertLess(rev_pos, meta_pos)

        # 不开放评价的景点类型均不渲染评价模块，且登录后也不能提交
        self.client.force_login(self.author)
        blocked_places = (
            self.origin_place,
            self.pending_place,
            self.pending_flag_place,
            self.synthetic_place,
            self.disabled_place,
        )
        for place in blocked_places:
            with self.subTest(code=place.code):
                detail = self.client.get(self._detail_url(place))
                self.assertEqual(detail.status_code, 200)
                self.assertNotIn('id="place-reviews"', detail.content.decode("utf-8"))
                post = self.client.post(
                    self._add_url(place),
                    {"body": "尝试越界发表", "request_key": f"gate-{place.code}"},
                )
                self.assertEqual(post.status_code, 409)
        self.assertEqual(PlaceReview.objects.count(), 0)

    def test_disabled_or_non_planning_real_place_keeps_visible_reviews_readonly(self):
        visible = PlaceReview.objects.create(place=self.real_place, author=self.author, body="停用前的真实参考评价")
        hidden = PlaceReview.objects.create(
            place=self.real_place,
            author=self.author,
            body="被隐藏的评价",
            status=ReviewStatus.HIDDEN,
            hidden_reason="违规内容",
        )
        self.real_place.is_enabled = False
        self.real_place.save(update_fields=["is_enabled"])

        self.client.force_login(self.author)
        resp = self.client.get(self._detail_url(self.real_place))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertIn('id="place-reviews"', body)
        self.assertIn("共 1 条评价", body)
        self.assertIn("停用前的真实参考评价", body)
        self.assertIn("已有评价仅作只读展示", body)
        self.assertTrue(resp.context["review_rows"][0]["is_author"])
        self.assertEqual(resp.context["review_rows"][0]["author_initial"], "麓")
        self.assertFalse(resp.context["review_needs_nickname_hint"])
        self.assertIn("我的</span>", body)
        self.assertNotIn('id="place-review-body"', body)
        self.assertNotIn("保存修改", body)
        self.assertNotIn("确认删除", body)
        self.assertNotIn("被隐藏的评价", body)
        self.assertNotIn(hidden.hidden_reason, body)

        post = self.client.post(
            self._add_url(self.real_place),
            {"body": "停用后新发", "request_key": "disabled-add"},
        )
        self.assertEqual(post.status_code, 409)

    def test_auth_and_ownership_isolation(self):
        review = PlaceReview.objects.create(place=self.real_place, author=self.author, body="作者原评价")

        # 未登录禁止发表、编辑、删除
        self.assertEqual(self.client.post(self._add_url(self.real_place), {"body": "匿名"}).status_code, 302)
        self.assertEqual(
            self.client.post(self._edit_url(self.real_place, review), {"body": "改", "expected_revision": 0}).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(self._delete_url(self.real_place, review), {"expected_revision": 0}).status_code,
            302,
        )

        # 非作者无权编辑或删除（404 不泄漏）
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.post(
                self._edit_url(self.real_place, review),
                {"body": "越权修改", "expected_revision": 0, "request_key": "other-edit"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                self._delete_url(self.real_place, review),
                {"expected_revision": 0, "request_key": "other-del"},
            ).status_code,
            404,
        )

        # 作者跨景点传 review_id 也返回 404
        self.client.force_login(self.author)
        self.assertEqual(
            self.client.post(
                self._edit_url(self.other_real, review),
                {"body": "跨景点修改", "expected_revision": 0, "request_key": "cross-edit"},
            ).status_code,
            404,
        )
        review.refresh_from_db()
        self.assertEqual(review.body, "作者原评价")
        self.assertEqual(review.status, ReviewStatus.VISIBLE)

    def test_validation_idempotency_revision_and_multiple_reviews(self):
        before_catalog_rev = CatalogState.current()
        self.client.force_login(self.author)

        # 拒绝空正文、纯空白、超过 1000 字
        for bad_body in ("", "   \n\t ", "评" * 1001):
            resp = self.client.post(
                self._add_url(self.real_place),
                {"body": bad_body, "request_key": f"bad-{len(bad_body)}"},
            )
            self.assertEqual(resp.status_code, 400)
        self.assertEqual(PlaceReview.objects.count(), 0)

        # 恰好 1000 字 + 首尾空白裁剪 + 幂等重投不重复创建
        exact_1000 = "游" * 1000
        add_payload = {"body": f"  {exact_1000}  ", "request_key": "idem-add-1"}
        r1 = self.client.post(self._add_url(self.real_place), add_payload)
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(r1["Location"], f"{self._detail_url(self.real_place)}#place-reviews")
        r2 = self.client.post(self._add_url(self.real_place), add_payload)
        self.assertEqual(r2.status_code, 302)
        self.assertEqual(PlaceReview.objects.count(), 1)
        first_review = PlaceReview.objects.get()
        self.assertEqual(first_review.body, exact_1000)

        # 同 request_key 换载荷被拒（409）
        conflict = self.client.post(
            self._add_url(self.real_place),
            {"body": "换一条内容", "request_key": "idem-add-1"},
        )
        self.assertEqual(conflict.status_code, 409)

        # 同一用户对同一景点可发表多条评价
        r3 = self.client.post(
            self._add_url(self.real_place),
            {"body": "同一用户的第二条评价", "request_key": "idem-add-2"},
        )
        self.assertEqual(r3.status_code, 302)
        self.assertEqual(PlaceReview.objects.filter(place=self.real_place, author=self.author).count(), 2)

        # 编辑：修订号冲突拒绝、正常编辑幂等重投、已编辑标记
        stale = self.client.post(
            self._edit_url(self.real_place, first_review),
            {"body": "过期修订", "expected_revision": 99, "request_key": "edit-stale"},
        )
        self.assertEqual(stale.status_code, 409)

        edit_payload = {"body": "更新后的正文", "expected_revision": 0, "request_key": "edit-ok-1"}
        e1 = self.client.post(self._edit_url(self.real_place, first_review), edit_payload)
        self.assertEqual(e1.status_code, 302)
        e2 = self.client.post(self._edit_url(self.real_place, first_review), edit_payload)
        self.assertEqual(e2.status_code, 302)
        first_review.refresh_from_db()
        self.assertEqual(first_review.body, "更新后的正文")
        self.assertEqual(first_review.revision, 1)
        self.assertIsNotNone(first_review.edited_at)

        # 确认不设星级/评分字段，且不推进 CatalogState.revision
        field_names = {f.name for f in PlaceReview._meta.get_fields()}
        self.assertTrue(field_names.isdisjoint({"rating", "score", "stars"}))
        self.assertEqual(CatalogState.current(), before_catalog_rev)

        # 删除：过期修订号拒绝、正常删除幂等、已删除后禁止再编辑/再删除
        second_review = PlaceReview.objects.exclude(pk=first_review.pk).get()
        bad_del = self.client.post(
            self._delete_url(self.real_place, second_review),
            {"expected_revision": 5, "request_key": "del-stale"},
        )
        self.assertEqual(bad_del.status_code, 409)

        del_payload = {"expected_revision": 0, "request_key": "del-ok-1"}
        self.assertEqual(self.client.post(self._delete_url(self.real_place, second_review), del_payload).status_code, 302)
        self.assertEqual(self.client.post(self._delete_url(self.real_place, second_review), del_payload).status_code, 302)
        second_review.refresh_from_db()
        self.assertEqual(second_review.status, ReviewStatus.DELETED)
        self.assertEqual(second_review.revision, 1)

        edit_deleted = self.client.post(
            self._edit_url(self.real_place, second_review),
            {"body": "复活尝试", "expected_revision": 1, "request_key": "edit-deleted"},
        )
        self.assertEqual(edit_deleted.status_code, 409)
        IdempotencyRecord.objects.filter(owner=self.author).exists()

    def test_hidden_review_author_only_and_edit_stays_hidden(self):
        review = PlaceReview.objects.create(place=self.real_place, author=self.author, body="待隐藏评价正文")
        sharing_services.review_hide_place_review(actor=self.staff, review=review, reason="含广告信息")
        review.refresh_from_db()
        self.assertEqual(review.status, ReviewStatus.HIDDEN)
        self.assertEqual(review.revision, 1)

        # 访客与其他用户不可见，且不计入公开评价条数
        for viewer in (None, self.other):
            if viewer is None:
                self.client.logout()
            else:
                self.client.force_login(viewer)
            resp = self.client.get(self._detail_url(self.real_place))
            html = resp.content.decode("utf-8")
            self.assertIn("暂无评价", html)
            self.assertIn("还没有景点评价。", html)
            self.assertNotIn("待隐藏评价正文", html)
            self.assertNotIn("含广告信息", html)

        # 作者本人可见「已被管理员隐藏」与理由，编辑后仍保持 hidden
        self.client.force_login(self.author)
        author_resp = self.client.get(self._detail_url(self.real_place))
        author_html = author_resp.content.decode("utf-8")
        self.assertIn("暂无评价", author_html)
        self.assertIn("待隐藏评价正文", author_html)
        self.assertIn("已被管理员隐藏", author_html)
        self.assertIn("含广告信息", author_html)

        edit_resp = self.client.post(
            self._edit_url(self.real_place, review),
            {"body": "作者修改后的隐藏评价", "expected_revision": 1, "request_key": "edit-hidden-1"},
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        review.refresh_from_db()
        self.assertEqual(review.status, ReviewStatus.HIDDEN)
        self.assertEqual(review.body, "作者修改后的隐藏评价")
        self.assertEqual(review.revision, 2)
        edit_html = edit_resp.content.decode("utf-8")
        self.assertIn("仍处于管理员隐藏状态，不会恢复公开", edit_html)
        self.assertIn("暂无评价", edit_html)

        self.client.logout()
        anon_after = self.client.get(self._detail_url(self.real_place)).content.decode("utf-8")
        self.assertNotIn("作者修改后的隐藏评价", anon_after)

    def test_nickname_fallback_ordering_and_pagination(self):
        r_no_profile = PlaceReview.objects.create(place=self.real_place, author=self.other, body="无档案用户评价")
        r_blank_nick = PlaceReview.objects.create(place=self.real_place, author=self.blank_nick_user, body="空白昵称评价")
        PlaceReview.objects.filter(pk=r_no_profile.pk).update(created_at=timezone.now() - timedelta(hours=2))
        PlaceReview.objects.filter(pk=r_blank_nick.pk).update(created_at=timezone.now() - timedelta(hours=1))

        # 再建 10 条作者评价，总数 12 条 -> 每页 10 条共 2 页
        for idx in range(10):
            item = PlaceReview.objects.create(
                place=self.real_place,
                author=self.author,
                body=f"分页评价-{idx:02d}",
            )
            PlaceReview.objects.filter(pk=item.pk).update(
                created_at=timezone.now() - timedelta(minutes=30 - idx)
            )

        p1 = self.client.get(self._detail_url(self.real_place), {"foo": "bar"})
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p1.context["visible_review_count"], 12)
        self.assertEqual(len(p1.context["review_rows"]), 10)
        self.assertEqual(p1.context["review_rows"][0]["body"], "分页评价-09")
        p1_html = p1.content.decode("utf-8")
        self.assertIn("共 12 条评价", p1_html)
        self.assertIn("麓山漫步者", p1_html)
        self.assertIn("foo=bar&amp;page=2#place-reviews", p1_html)

        p2 = self.client.get(self._detail_url(self.real_place), {"foo": "bar", "page": 2})
        self.assertEqual(p2.status_code, 200)
        self.assertEqual([r["body"] for r in p2.context["review_rows"]], ["空白昵称评价", "无档案用户评价"])
        self.assertEqual([r["author_nickname"] for r in p2.context["review_rows"]], ["旅行者", "旅行者"])
        self.assertEqual([r["author_initial"] for r in p2.context["review_rows"]], ["旅", "旅"])
        self.assertEqual([r["is_author"] for r in p2.context["review_rows"]], [False, False])
        p2_html = p2.content.decode("utf-8")
        self.assertIn("foo=bar&amp;page=1#place-reviews", p2_html)

    def test_nickname_hint_is_author_and_static_versioning_context(self):
        PlaceReview.objects.create(place=self.real_place, author=self.author, body="带昵称作者的评价")
        PlaceReview.objects.create(place=self.real_place, author=self.other, body="无昵称用户的评价")

        # 未设置昵称用户登录：显示「当前将以“旅行者”展示」与个人资料链接，不暴露真实用户名
        for no_nick_user in (self.other, self.blank_nick_user):
            self.client.force_login(no_nick_user)
            resp = self.client.get(self._detail_url(self.real_place))
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.context["review_needs_nickname_hint"])
            html = resp.content.decode("utf-8")
            self.assertIn("当前将以“旅行者”展示", html)
            self.assertIn(reverse("accounts:profile"), html)
            self.assertIn("可前往个人资料设置昵称", html)
            reviews_block = re.search(r'<section[^>]*id="place-reviews".*?</section>', html, flags=re.S)
            self.assertIsNotNone(reviews_block)
            self.assertNotIn(no_nick_user.username, reviews_block.group(0))
            self.assertIn("workflow.css?v=3", html)
            self.assertIn("place_reviews.js?v=2", html)

        # 未登录访客在整页中均看不到任何登录用户名
        self.client.logout()
        anon_html = self.client.get(self._detail_url(self.real_place)).content.decode("utf-8")
        self.assertNotIn(self.other.username, anon_html)
        self.assertNotIn(self.blank_nick_user.username, anon_html)

        # 已设置昵称用户登录：不显示昵称设置提示，且仅本人评价标「我的」
        self.client.force_login(self.author)
        author_resp = self.client.get(self._detail_url(self.real_place))
        self.assertFalse(author_resp.context["review_needs_nickname_hint"])
        self.assertEqual([row["is_author"] for row in author_resp.context["review_rows"]], [False, True])
        author_html = author_resp.content.decode("utf-8")
        self.assertNotIn("当前将以“旅行者”展示", author_html)
        self.assertIn('<span class="comment-feed-badge place-review-badge is-mine">我的</span>', author_html)


class PlaceReviewViewportBrowserTests(StaticLiveServerTestCase):
    def test_place_detail_and_manage_comments_tabs_on_desktop_and_mobile(self):
        User = get_user_model()
        password = "Passw0rd!2026"
        author = User.objects.create_user("ui-rev-author", password=password)
        Profile.objects.create(user=author, nickname="视口测试旅人")
        no_nick_user = User.objects.create_user("ui-rev-nonick", password=password)
        staff = User.objects.create_user("ui-rev-staff", password=password, is_staff=True)

        place = Place.objects.create(
            code="UI-REAL-01",
            name="橘子洲景区",
            kind=PlaceKind.ATTRACTION,
            summary="湘江江心洲",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
            coordinate_status=CoordinateStatus.VERIFIED,
            latitude=28.192,
            longitude=112.962,
        )
        PlaceVersion.objects.create(place=place, version_no=1)
        empty_place = Place.objects.create(
            code="UI-REAL-02",
            name="岳麓山空态测试点",
            kind=PlaceKind.ATTRACTION,
            summary="空状态验证景点",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
            verification_status=VerificationStatus.VERIFIED,
        )
        PlaceVersion.objects.create(place=empty_place, version_no=1)
        for idx in range(11):
            PlaceReview.objects.create(place=place, author=author, body=f"预置浏览器评价-{idx:02d}")

        script = r"""
const assert = require('node:assert/strict');
const { chromium } = require(require.resolve('playwright', { paths: [process.cwd()] }));
const [base, authorUser, noNickUser, staffUser, password, placeUrl, emptyPlaceUrl, profileUrl, commentsUrl] = process.argv.slice(1);

(async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', headless: true });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', err => errors.push(String(err)));
    page.on('console', msg => { if (msg.type() === 'error') errors.push(msg.text()); });
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin === base) return route.continue();
      // Keep comment tests offline while allowing the map fallback to render.
      if (url.hostname === 'webapi.amap.com' || url.hostname === 'api.map.baidu.com') {
        return route.fulfill({contentType:'application/javascript', body:'/* SDK omitted */'});
      }
      return route.abort();
    });

    async function assertNoOverflow(label) {
      for (const vp of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
        await page.setViewportSize(vp);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
        assert.equal(overflow, false, `${label} overflow at ${vp.width}px`);
      }
      await page.setViewportSize({ width: 1440, height: 900 });
    }

    async function assertHeaderActionsInline(label) {
      for (const vp of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
        await page.setViewportSize(vp);
        const firstCard = page.locator('.place-review-card').first();
        const headBox = await firstCard.locator('.place-review-card-head').boundingBox();
        const editBtn = firstCard.locator('[data-review-toggle="edit"]');
        const deleteBtn = firstCard.locator('[data-review-toggle="delete"]');
        const editBox = await editBtn.boundingBox();
        const delBox = await deleteBtn.boundingBox();
        assert.ok(headBox && editBox && delBox, `${label} missing action boxes at ${vp.width}px`);
        assert.ok(Math.abs(editBox.y - delBox.y) < 6, `${label} actions stacked vertically at ${vp.width}px`);
        assert.ok(editBox.x + editBox.width <= delBox.x + 2, `${label} edit not left of delete at ${vp.width}px`);
        assert.ok(delBox.x + delBox.width <= headBox.x + headBox.width + 2, `${label} actions overflow head at ${vp.width}px`);
        assert.ok(editBox.width + delBox.width < headBox.width * 0.55, `${label} actions should stay compact, not full-width at ${vp.width}px`);
      }
      await page.setViewportSize({ width: 1440, height: 900 });
    }

    // 1. 景点详情页：空态 + 无昵称提示 + 隐私隔离
    await page.goto(base + '/accounts/login/');
    await page.locator('[name=username]').fill(noNickUser);
    await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForNavigation(), page.locator('button[type=submit]').click()]);

    await page.goto(base + emptyPlaceUrl);
    await page.locator('#place-reviews.is-enhanced').waitFor();
    assert.match(await page.locator('.place-review-empty').innerText(), /还没有景点评价/);
    assert.equal(await page.locator('.place-review-empty-icon svg').count(), 1);
    const nickHint = page.locator('.place-review-nickname-hint');
    assert.match(await nickHint.innerText(), /当前将以“旅行者”展示/);
    assert.equal(await nickHint.locator('a').getAttribute('href'), profileUrl);
    assert.equal((await page.locator('#place-reviews').innerText()).includes(noNickUser), false);
    await assertNoOverflow('place-detail-empty-and-nickname-hint');

    // 2. 登录有昵称作者：验证头像首字、头部左右分栏与同行操作、字数统计、编辑取消、删除二次确认、分页
    await context.clearCookies();
    await page.goto(base + '/accounts/login/');
    await page.locator('[name=username]').fill(authorUser);
    await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForNavigation(), page.locator('button[type=submit]').click()]);

    await page.goto(base + placeUrl);
    await page.locator('#place-reviews.is-enhanced').waitFor();
    await assertNoOverflow('place-detail-initial');
    await assertHeaderActionsInline('place-detail-initial');
    assert.equal(await page.locator('.place-review-card').first().locator('.place-review-avatar').innerText(), '视');
    assert.equal(await page.locator('.place-review-card').first().locator('.place-review-badge.is-mine').innerText(), '我的');
    assert.equal(await page.locator('.place-review-nickname-hint').count(), 0);

    // 实时字数统计：0 -> 正常 -> 接近上限(>=900) -> 超限(>1000)
    const addTextarea = page.locator('#place-review-body');
    const addCounter = page.locator('.place-review-form [data-review-counter]');
    assert.equal(await addCounter.innerText(), '0 / 1000');
    await addTextarea.fill('1234567890');
    assert.equal(await addCounter.innerText(), '10 / 1000');
    await addTextarea.fill('游'.repeat(905));
    assert.match(await addCounter.innerText(), /905 \/ 1000（接近字数上限）/);
    assert.equal(await addCounter.evaluate(el => el.classList.contains('is-near-limit')), true);
    await addTextarea.evaluate(el => {
      el.value = '超'.repeat(1005);
      el.dispatchEvent(new Event('input', { bubbles: true }));
    });
    assert.match(await addCounter.innerText(), /1005 \/ 1000（已超出字数上限）/);
    assert.equal(await addCounter.evaluate(el => el.classList.contains('is-over-limit')), true);

    await addTextarea.fill('浏览器实测发表评价');
    assert.equal(await addCounter.innerText(), '9 / 1000');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '提交评价' }).click()]);
    assert.match(await page.locator('#place-reviews').innerText(), /共 12 条评价/);
    assert.match(await page.locator('.place-review-list').innerText(), /浏览器实测发表评价/);

    // 点击「编辑」展开编辑区，修改后点「取消」收起且还原内容不提交
    const firstCard = page.locator('.place-review-card').first();
    await firstCard.locator('[data-review-toggle="edit"]').click();
    assert.equal(await firstCard.locator('.place-review-edit').evaluate(el => el.open), true);
    assert.equal(await firstCard.locator('[data-review-toggle="edit"]').getAttribute('aria-expanded'), 'true');
    await firstCard.locator('.place-review-edit-form textarea').fill('临时取消文本');
    await assertNoOverflow('place-detail-edit-open');
    await firstCard.locator('[data-review-cancel="edit"]').click();
    assert.equal(await firstCard.locator('.place-review-edit').evaluate(el => el.open), false);
    assert.equal(await firstCard.locator('[data-review-toggle="edit"]').getAttribute('aria-expanded'), 'false');
    assert.equal(await firstCard.locator('.place-review-edit-form textarea').inputValue(), '浏览器实测发表评价');

    // 再次点击「编辑」提交保存
    await firstCard.locator('[data-review-toggle="edit"]').click();
    await firstCard.locator('.place-review-edit-form textarea').fill('浏览器实测修改后评价');
    await Promise.all([page.waitForNavigation(), firstCard.getByRole('button', { name: '保存修改' }).click()]);
    assert.match(await page.locator('.place-review-list').innerText(), /浏览器实测修改后评价/);
    assert.match(await page.locator('.place-review-list').innerText(), /已编辑/);

    // 防误删二次确认：第一次点「删除」只展开确认条，点「取消」不删除；再点「删除」+「确认删除」才提交
    const editedCard = page.locator('.place-review-card').first();
    await editedCard.locator('[data-review-toggle="delete"]').click();
    assert.equal(await editedCard.locator('.place-review-delete').evaluate(el => el.open), true);
    assert.match(await editedCard.locator('.place-review-delete-confirm').innerText(), /确认删除这条评价吗/);
    await assertNoOverflow('place-detail-delete-confirm-open');
    await editedCard.locator('[data-review-cancel="delete"]').click();
    assert.equal(await editedCard.locator('.place-review-delete').evaluate(el => el.open), false);
    assert.match(await page.locator('#place-reviews').innerText(), /共 12 条评价/);

    await editedCard.locator('[data-review-toggle="delete"]').click();
    await Promise.all([page.waitForNavigation(), editedCard.getByRole('button', { name: '确认删除' }).click()]);
    assert.match(await page.locator('#place-reviews').innerText(), /共 11 条评价/);

    await Promise.all([page.waitForNavigation(), page.locator('.place-review-pagination-links a', { hasText: '下一页' }).click()]);
    assert.equal(await page.locator('.place-review-card').count(), 1);
    await assertNoOverflow('place-detail-page2');

    // 3. 管理端 /manage/comments/ 切换景点评价标签并执行隐藏
    await context.clearCookies();
    await page.goto(base + '/accounts/login/');
    await page.locator('[name=username]').fill(staffUser);
    await page.locator('[name=password]').fill(password);
    await Promise.all([page.waitForNavigation(), page.locator('button[type=submit]').click()]);

    await page.goto(base + commentsUrl);
    await assertNoOverflow('manage-comments-default-tab');
    await Promise.all([page.waitForNavigation(), page.locator('.manage-comments-tabs a', { hasText: '景点评价' }).click()]);
    assert.match(page.url(), /tab=place_reviews/);
    await assertNoOverflow('manage-comments-place-reviews-tab');

    await page.locator('.manage-reason-input').first().fill('浏览器视口测试隐藏理由');
    await Promise.all([page.waitForNavigation(), page.getByRole('button', { name: '隐藏评价' }).first().click()]);
    assert.match(await page.locator('.manage-moderation-list-panel').innerText(), /处理理由：浏览器视口测试隐藏理由/);
    await assertNoOverflow('manage-comments-after-hide');

    assert.deepEqual(errors, [], 'Unexpected browser errors: ' + errors.join('; '));
    console.log(JSON.stringify({ passed: true }));
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exit(1); });
"""
        run = subprocess.run(
            [
                "node",
                "-e",
                script,
                self.live_server_url,
                author.username,
                no_nick_user.username,
                staff.username,
                password,
                reverse("catalog:place_detail", args=[place.code]),
                reverse("catalog:place_detail", args=[empty_place.code]),
                reverse("accounts:profile"),
                reverse("management:comments"),
            ],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue(json.loads(run.stdout.strip().splitlines()[-1])["passed"])
        self.assertEqual(PlaceReview.objects.filter(place=place, status=ReviewStatus.HIDDEN).count(), 1)
        self.assertEqual(
            ReviewLog.objects.filter(target_type="place_review", action=ReviewAction.HIDE_PLACE_REVIEW).count(),
            1,
        )
