"""Install the curated Changsha examples after importing the real catalog."""

from dataclasses import dataclass
from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Profile
from planning import services as planning
from planning.errors import DomainError
from planning.models import Trip
from sharing import services as sharing
from sharing.models import PublicRoute


@dataclass(frozen=True)
class Example:
    key: str
    title: str
    summary: str
    stops: tuple[str, ...]
    budget_cents: int
    reservations: tuple[str, ...] = ()


EXAMPLES = (
    Example(
        "yuelu", "岳麓山与书院一日游",
        "书院和岳麓山按已预约安排。",
        ("CS-REAL-24", "CS-REAL-30", "CS-REAL-32"), 5000,
        ("CS-REAL-24", "CS-REAL-30"),
    ),
    Example(
        "museums", "长沙博物馆与公园一日游",
        "两家博物馆按已预约安排。",
        ("CS-REAL-04", "CS-REAL-32", "CS-REAL-21"), 0,
        ("CS-REAL-04", "CS-REAL-21"),
    ),
    Example(
        "family", "动物园与世界之窗亲子游",
        "上午看动物，下午逛世界之窗，两站各留约三小时。",
        ("CS-REAL-10", "CS-REAL-01"), 25000,
    ),
)


class Command(BaseCommand):
    help = "在已启用长沙真实景点资料后，核算并安装路线广场示例。"

    def handle(self, *args, **options):
        created = []
        with transaction.atomic():
            owner, _ = get_user_model().objects.get_or_create(
                username="short-trip-example-publisher",
                defaults={"is_active": False, "password": make_password(None)},
            )
            if owner.is_active or owner.is_staff or owner.is_superuser or owner.has_usable_password():
                raise CommandError("示例发布账号已被占用。")
            profile, _ = Profile.objects.get_or_create(user=owner, defaults={"nickname": "系统示例"})
            if profile.nickname != "系统示例":
                raise CommandError("示例发布账号的公开昵称不匹配。")

            existing = set(PublicRoute.objects.exclude(sample_key=None).values_list("sample_key", flat=True))
            for example in EXAMPLES:
                if example.key in existing:
                    continue
                try:
                    route_id = self.publish_example(owner, example)
                except DomainError as error:
                    raise CommandError(f"{example.title}发布失败。{error.message}") from error
                created.append((route_id, example.title))

        for route_id, title in created:
            self.stdout.write(f"已发布示例 #{route_id} {title}")
        if not created:
            self.stdout.write("示例路线已安装。")

    def publish_example(self, owner, example):
        order = list(example.stops)
        trip = Trip.objects.create(owner=owner, name=example.title, trip_date=date(2026, 11, 7))
        planning.confirm_conditions(
            user=owner, trip=trip, expected_revision=trip.revision,
            data={
                "origin_code": "CS-START-PRESET-01",
                "depart_sod": 9 * 3600,
                "deadline_sod": 19 * 3600,
                "budget_cents": example.budget_cents,
                "candidate_codes": order,
                "must_visit_codes": order,
                "reservation_codes": example.reservations,
            },
        )
        trip.refresh_from_db()
        plan = planning.save_draft_order(trip=trip, expected_revision=trip.revision, order=order)
        trip.refresh_from_db()
        result, _ = sharing.publish_route(
            user=owner, trip=trip, expected_revision=trip.revision,
            request_key=f"example-route-{example.key}", title=example.title, summary=example.summary,
            plan_id=plan.pk, confirmed_fields=sharing.PUBLISH_CONFIRMATIONS,
        )
        PublicRoute.objects.filter(pk=result["route_id"]).update(sample_key=example.key)
        return result["route_id"]
