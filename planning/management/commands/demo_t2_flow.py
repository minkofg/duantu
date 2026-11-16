"""可重复执行的五景点人工闭环演示（走 Django HTTP 入口，不使用内部方法）。

用法（项目根目录）：
    .venv\\Scripts\\python.exe manage.py demo_t2_flow
    .venv\\Scripts\\python.exe manage.py demo_t2_flow --password '你的临时密码'

密码不硬编码：省略 --password 时自动生成一次性密码并打印，便于本机临时使用。
`--reset` 只清理**本演示账号自己**的行程，不动演示库里的其他账号与数据。
演示库为项目根目录的 db.sqlite3，与测试库 test_db.sqlite3 分离。
"""

from __future__ import annotations

import secrets

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.test import Client

from catalog.models import CatalogState, Place, PlaceVersion
from planning.models import CandidateEntry, PlanVersion, Trip
from planning.services import purge_trip

CANDIDATES = ("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E")


def hhmm(seconds) -> str:
    if seconds is None:
        return "—"
    return f"{int(seconds) // 3600:02d}:{int(seconds) % 3600 // 60:02d}"


class Command(BaseCommand):
    help = "跑一遍五景点人工完整闭环并打印每一步的真实结果。"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--username", default="demo")
        parser.add_argument("--password", default=None, help="省略则生成一次性密码并打印。")
        parser.add_argument("--reset", action="store_true", help="删除本演示账号自己的既有行程后重建。")

    # ------------------------------------------------------------------ #
    def handle(self, *args, **options) -> None:
        username = options["username"]
        password = options["password"] or secrets.token_urlsafe(12)
        generated = options["password"] is None

        call_command("import_synthetic_catalog", verbosity=0)
        self.stdout.write(f"公共资料已就绪：catalog revision={CatalogState.current()}")

        user, created = User.objects.get_or_create(username=username)
        user.set_password(password)
        user.save()
        if options["reset"]:
            for existing in Trip.objects.filter(owner=user):
                purge_trip(existing)
        for code in CANDIDATES:
            entry, _ = CandidateEntry.objects.get_or_create(owner=user, place=Place.objects.get(code=code))
            entry.is_must_visit = code == "SYN-A"
            entry.save(update_fields=["is_must_visit"])
        self.stdout.write(
            f"演示用户 {username} {'已创建' if created else '已存在'}；候选清单 5 个景点，必去 SYN-A"
        )

        client = Client()
        assert client.login(username=username, password=password), "演示用户登录失败"

        trip = self._create_trip(client, user, "五景点人工闭环演示")
        condition = self._confirm(client, trip, budget="50.00", reservations=("SYN-D",))
        self.stdout.write(
            f"[1] 行程 #{trip.pk} 条件 v{condition.version_no}：出发 {hhmm(condition.depart_sod)} "
            f"截止 {hhmm(condition.deadline_sod)} 预算 {condition.budget_cents} 分，含 12:00-13:00 固定休息"
        )

        order = ["SYN-A", "SYN-B", "SYN-D"]
        self._draft(client, trip, order)
        self._preview(client, trip, order)
        preview = self._latest_preview(trip)
        self._print_result("[2] 首轮预览", preview.result_snapshot)

        self._adopt(client, trip, preview, "demo-adopt")
        self._start(client, trip)
        trip.refresh_from_db()
        self.stdout.write(f"[3] 已开始执行；冻结资料版本 {len(trip.frozen_versions)} 个，标签也一并冻结")

        # ---- 进行中活动：只报告实际开始，不给预计离开 ----
        self._report(client, trip, "demo-active", current="11:00", place_code="SYN-A",
                     arrive="10:00", visit_start="10:00")
        trip.refresh_from_db()
        self.stdout.write(
            f"[4] 报告 SYN-A 实际 10:00 开始游览、当前 11:00，未给预计离开；"
            f"活动状态={'仍在游览' if trip.current_activity_place_id else '未建立'}（与是否填预测无关）"
        )
        self._draft(client, trip, ["SYN-B", "SYN-D"])
        self._preview(client, trip, ["SYN-B", "SYN-D"])
        self._print_result("[5] 缺预计离开时的剩余核算", self._latest_preview(trip).result_snapshot)

        # ---- 补预计离开：旧预览失效，重新核算仍如实报出阻断项 ----
        self._report(client, trip, "demo-forecast", current="11:30", place_code="SYN-A",
                     estimated_leave="13:00")
        trip.refresh_from_db()
        stale = trip.previews.filter(is_valid=False).count()
        self.stdout.write(f"[6] 补报预计离开 13:00；此前预览已失效 {stale} 个（执行事实更新会作废旧预览）")
        self._preview(client, trip, ["SYN-B", "SYN-D"])
        self._print_result("[7] 重新核算的剩余计划（活动尚未确认，仍不能正式通过）",
                           self._latest_preview(trip).result_snapshot)
        refused = client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {
                "preview_id": self._latest_preview(trip).pk,
                "expected_revision": trip.revision,
                "request_key": "demo-adopt-refused",
            },
        )
        self.stdout.write(f"[8] 此时采用被拒绝：HTTP {refused.status_code}（未通过完整核算的预览不能采用）")

        # ---- 确认实际离开与结果，并登记已完成的固定休息 ----
        self._report(client, trip, "demo-leave", current="12:05", place_code="SYN-A",
                     leave="12:00", result="completed")
        self._report(client, trip, "demo-rest", current="13:05", rest_start="12:00", rest_end="13:00",
                     rest_kind="done", rest_note="按计划休息")
        trip.refresh_from_db()
        self.stdout.write(
            f"[9] 报告实际离开 12:00、游览完成、12:00-13:00 休息已完成；当前活动已清空="
            f"{trip.current_activity_place_id is None}"
        )

        # ---- 重新核算剩余计划并采用（剩余采用闭环）----
        self._preview(client, trip, ["SYN-B", "SYN-D"])
        remaining = self._latest_preview(trip)
        self._print_result("[10] 完成 SYN-A 后的剩余计划", remaining.result_snapshot)
        self._adopt(client, trip, remaining, "demo-adopt-remaining")
        trip.refresh_from_db()
        self.stdout.write(
            f"[11] 已采用剩余计划 v{trip.adopted_plan.version_no}"
            f"（历史计划版本仍保留：{list(trip.plans.values_list('version_no', 'kind'))}）"
        )

        # ---- 累计超支 ----
        for key, code, yuan in (("demo-pay-a", "SYN-A", "30.00"), ("demo-pay-b", "SYN-B", "25.00")):
            self._report(client, trip, key, place_code=code, payment_yuan=yuan)
        trip.refresh_from_db()
        deviations = list(trip.deviations.values_list("kind", "amount_cents"))
        self.stdout.write(f"[12] 已付门票合计 {sum(p.amount_cents or 0 for p in trip.payments.all())} 分；历史偏差 {deviations}")

        # ---- 合法纠错：把已付门票从 30 元改成 20 元（留前后值）----
        payment = trip.payments.get(place__code="SYN-A")
        self._correct(client, trip, "demo-correct", target="payment", target_id=payment.pk,
                      field="amount_cents", new_value="20.00", reason="实际用了优惠票")
        trip.refresh_from_db()
        correction = trip.corrections.order_by("-id").first()
        self.stdout.write(
            f"[13] 纠错 {correction.field}：{correction.old_value} → {correction.new_value}"
            f"（说明：{correction.reason}）；旧预览已失效"
        )

        # ---- 改预算生成新条件版本，旧偏差仍在 ----
        self._confirm(client, trip, budget="60.00", reservations=("SYN-D",))
        trip.refresh_from_db()
        self.stdout.write(
            f"[14] 执行中调整预算为 {trip.current_condition.budget_cents} 分（条件 v{trip.current_condition.version_no}）；"
            f"旧失败与偏差仍在：{list(trip.deviations.values_list('kind', flat=True))}"
        )

        # ---- 实际返回起点并结束 ----
        self._report(client, trip, "demo-back", current="16:00", current_location_code="SYN-O0")
        self._finish(client, trip, "demo-finish")
        trip.refresh_from_db()
        self.stdout.write(
            f"[15] 已返回起点并结束：status={trip.status}；结束偏差={list(trip.deviations.values_list('kind', flat=True))}"
        )

        # ---- 五景点同日尝试：另起一份未开始行程，给出具体冲突 ----
        self.stdout.write("[16] 五景点同日尝试（另起一份行程，应给出具体冲突）：")
        probe = self._create_trip(client, user, "五景点同日尝试")
        self._confirm(client, probe, budget="200.00", rests=(), reservations=("SYN-D",))
        full = list(CANDIDATES)
        self._draft(client, probe, full)
        self._preview(client, probe, full)
        self._print_result("", self._latest_preview(probe).result_snapshot, indent="      ")

        self.stdout.write("")
        self.stdout.write(f"演示账号：{username}")
        if generated:
            self.stdout.write(f"一次性密码（仅本次打印，不写入源码）：{password}")
        self.stdout.write("浏览器入口：http://127.0.0.1:8000/")
        self.stdout.write(f"演示行程工作台：http://127.0.0.1:8000/planning/trips/{trip.pk}/")
        self.stdout.write(f"演示执行页：http://127.0.0.1:8000/execution/trips/{trip.pk}/")
        self.stdout.write(
            f"当前公共资料修订号={CatalogState.current()}；最新资料版本数={PlaceVersion.objects.count()}；"
            f"该行程计划版本数={PlanVersion.objects.filter(trip=trip).count()}"
        )

    # ------------------------------------------------------------------ #
    def _create_trip(self, client, user, name: str) -> Trip:
        client.post("/planning/trips/new/", {"name": name, "trip_date": "2026-10-24"})
        return Trip.objects.filter(owner=user).latest("pk")

    def _confirm(self, client, trip: Trip, *, budget: str, rests=(("12:00", "13:00"),), reservations=()):
        trip.refresh_from_db()
        client.post(
            f"/planning/trips/{trip.pk}/conditions/",
            {
                "expected_revision": trip.revision,
                "origin_code": "SYN-O0",
                "depart": "09:45",
                "deadline": "18:00",
                "budget_yuan": budget,
                "interest_tags": ["历史", "自然"],
                "rest_start": [item[0] for item in rests],
                "rest_end": [item[1] for item in rests],
                "reservation_codes": list(reservations),
            },
        )
        trip.refresh_from_db()
        return trip.current_condition

    def _draft(self, client, trip: Trip, order: list[str]) -> None:
        trip.refresh_from_db()
        client.post(
            f"/planning/trips/{trip.pk}/draft/", {"expected_revision": trip.revision, "order": order}
        )

    def _preview(self, client, trip: Trip, order: list[str]) -> None:
        trip.refresh_from_db()
        client.post(
            f"/planning/trips/{trip.pk}/preview/", {"expected_revision": trip.revision, "order": order}
        )

    def _latest_preview(self, trip: Trip):
        trip.refresh_from_db()
        return trip.previews.order_by("-created_at").first()

    def _adopt(self, client, trip: Trip, preview, key: str) -> None:
        trip.refresh_from_db()
        response = client.post(
            f"/planning/trips/{trip.pk}/adopt/",
            {"preview_id": preview.pk, "expected_revision": trip.revision, "request_key": key},
        )
        if response.status_code != 302:
            self.stderr.write(f"采用失败 HTTP {response.status_code}")
            raise SystemExit(1)

    def _start(self, client, trip: Trip) -> None:
        trip.refresh_from_db()
        response = client.post(
            f"/execution/trips/{trip.pk}/start/",
            {"expected_revision": trip.revision, "request_key": "demo-start"},
        )
        if response.status_code != 302:
            self.stderr.write(f"开始失败 HTTP {response.status_code}")
            raise SystemExit(1)

    def _report(self, client, trip: Trip, key: str, **fields) -> None:
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": key}
        payload.update(fields)
        response = client.post(f"/execution/trips/{trip.pk}/report/", payload)
        if response.status_code != 302:
            self.stderr.write(f"报告 {key} 失败 HTTP {response.status_code}")
            raise SystemExit(1)

    def _correct(self, client, trip: Trip, key: str, **fields) -> None:
        trip.refresh_from_db()
        payload = {"expected_revision": trip.revision, "request_key": key}
        payload.update(fields)
        response = client.post(f"/execution/trips/{trip.pk}/correct/", payload)
        if response.status_code != 302:
            self.stderr.write(f"纠错 {key} 失败 HTTP {response.status_code}")
            raise SystemExit(1)

    def _finish(self, client, trip: Trip, key: str) -> None:
        trip.refresh_from_db()
        response = client.post(
            f"/execution/trips/{trip.pk}/finish/",
            {"expected_revision": trip.revision, "request_key": key},
        )
        if response.status_code != 302:
            self.stderr.write(f"结束失败 HTTP {response.status_code}")
            raise SystemExit(1)

    def _print_result(self, label: str, result: dict, indent: str = "      ") -> None:
        if label:
            self.stdout.write(
                f"{label}：可核算={result.get('fully_calculable')} 时间轴可行={result.get('timeline_feasible')} "
                f"预算通过={result.get('budget_passed')} 正式通过={result.get('formally_passed')} "
                f"结束={hhmm(result.get('finish_sod'))} 累计门票={result.get('cumulative_ticket_cents')} 分"
            )
        for segment in result.get("segments", []):
            where = (
                f"{segment['from_node_id']}->{segment['to_node_id']}"
                if segment["kind"] == "drive"
                else segment["node_id"]
            )
            self.stdout.write(
                f"{indent}{segment['kind']:<14} {hhmm(segment['start_sod'])}-{hhmm(segment['end_sod'])} {where}"
            )
        for conflict in result.get("conflicts", []):
            self.stdout.write(f"{indent}{conflict['code']}：{conflict['message']}")
        for deviation in result.get("deviations", []):
            self.stdout.write(f"{indent}{deviation['code']}：{deviation['message']}")
