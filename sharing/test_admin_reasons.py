from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse

from . import tests as support
from . import services
from .models import CommentStatus, PublicRouteComment, PublicStatus, ReviewLog


class ReviewReasonTests(support.SharingBase):
    def records(self):
        trip, _ = self.publish_trip()
        route = self.route_of(trip)
        services.add_comment(user=self.bob, route=route, body="测试审核意见", request_key="reason-comment")
        reviewer = get_user_model().objects.create_superuser("reason-reviewer", password="Review-Only-2026!")
        self.client.force_login(reviewer)
        return route, PublicRouteComment.objects.get(public_route=route), reviewer

    def test_all_moderation_actions_store_the_custom_reason(self):
        route, comment, reviewer = self.records()
        for model, item, action in (
            ("publicroutecomment", comment, "hide_selected"),
            ("publicroutecomment", comment, "delete_selected_logically"),
            ("publicroute", route, "takedown_selected"),
        ):
            with self.subTest(action=action):
                response = self.client.post(reverse(f"admin:sharing_{model}_changelist"), {
                    "action": action, "index": "0", "_selected_action": [item.pk], "reason": "  广告引流，请移除推广内容  ",
                })
                self.assertEqual(response.status_code, 302)
                self.assertEqual(ReviewLog.objects.filter(actor=reviewer).latest("pk").reason, "广告引流，请移除推广内容")

    def test_too_long_reason_has_clear_feedback_and_changes_nothing(self):
        route, _, reviewer = self.records()
        response = self.client.post(reverse("admin:sharing_publicroute_changelist"), {
            "action": "takedown_selected", "index": "0", "_selected_action": [route.pk], "reason": "长" * 201,
        }, follow=True)
        self.assertContains(response, "审核理由最多填写200个字")
        route.refresh_from_db()
        self.assertEqual(route.status, PublicStatus.PUBLISHED)
        self.assertFalse(ReviewLog.objects.filter(actor=reviewer).exists())

    def test_legacy_submission_without_reason_keeps_default(self):
        route, _, reviewer = self.records()
        self.client.post(reverse("admin:sharing_publicroute_changelist"), {
            "action": "takedown_selected", "index": "0", "_selected_action": [route.pk],
        })
        self.assertEqual(ReviewLog.objects.get(actor=reviewer).reason, "管理员批量下架")

    def test_staff_needs_model_review_permission(self):
        route, _, _ = self.records()
        staff = get_user_model().objects.create_user("reason-staff", password=None, is_staff=True)
        self.client.force_login(staff)
        url = reverse("admin:sharing_publicroute_changelist")
        data = {"action": "takedown_selected", "index": "0", "_selected_action": [route.pk], "reason": "违规广告"}
        self.assertEqual(self.client.post(url, data).status_code, 403)
        route.refresh_from_db()
        self.assertEqual(route.status, PublicStatus.PUBLISHED)
        staff.user_permissions.add(Permission.objects.get(codename="change_publicroute"))
        self.client.force_login(staff)
        page = self.client.get(url)
        self.assertContains(page, 'name="reason"')
        self.assertContains(page, "takedown_selected")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(ReviewLog.objects.get(actor=staff).reason, "违规广告")
