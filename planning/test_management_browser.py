import json
import os
from io import StringIO
from pathlib import Path
import subprocess
from datetime import date, timedelta
from django.utils import timezone

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command

from catalog.models import CatalogDataset, CatalogState, Place, PlaceVersion
from sharing.models import PublicRoute, PublicStatus, ReviewLog
from . import management_metrics
from .models import AiLedger, IdempotencyRecord
from .test_realdata_business_v8 import TEST_PASSWORD, V8ImportedCatalogMixin


class ManagementBrowserTests(V8ImportedCatalogMixin, StaticLiveServerTestCase):
    def test_statistics_moderation_and_human_unit_editors(self):
        call_command("seed_example_routes", stdout=StringIO())
        route = PublicRoute.objects.filter(status=PublicStatus.PUBLISHED).first()
        place = Place.objects.get(code="CS-REAL-32")
        original = place.latest_version()
        expired_dataset = CatalogDataset.objects.create(key="QA-ADMIN-EXPIRED", title="待核验测试资料", checked_at=date(2020, 1, 1))
        expired_place = Place.objects.create(code="QA-ADMIN-EXPIRED", name="待核验示例景点", kind="attraction",
            is_synthetic=False, is_enabled=False, planning_allowed=False, dataset=expired_dataset)
        PlaceVersion.objects.create(place=expired_place, version_no=1)
        before_revision = CatalogState.current()
        for scope in (management_metrics.MULTIDAY_SCOPE, "assistant-deepseek"):
            IdempotencyRecord.objects.bulk_create([
                IdempotencyRecord(owner=self.user, scope=scope, key=f"browser-paging-{i}", payload_hash="fixture",
                    response_json={"status": "input_error", "error_code": "INVALID_INPUT", "message": "条件不足"}
                        if scope == management_metrics.MULTIDAY_SCOPE else {"error": "budget", "chat": "PRIVATE_BROWSER_CHAT"})
                for i in range(60)
            ])
            IdempotencyRecord.objects.filter(scope=scope).update(created_at=timezone.now() - timedelta(days=1))
        IdempotencyRecord.objects.create(owner=self.user, scope=management_metrics.MULTIDAY_SCOPE,
            key="browser-multiday-summary", payload_hash="test-fixture", response_json={
                "status": "passed", "days": 3, "active_days": 3, "duration_ms": 125,
                "search_counts": {"submissions": 640, "calculations": 20, "cache_hits": 620},
                "stop_reason": "budget_exhausted", "adopted": True,
            })
        IdempotencyRecord.objects.create(owner=self.user, scope="assistant-deepseek", key="browser-chat",
            payload_hash="test-fixture", response_json={"tool": "chat", "arguments": {"reply": "PRIVATE_BROWSER_CHAT"}})
        AiLedger.objects.create(call_uid="browser-known-call", stage="assistant-tools", status="settled",
            reserved_micros=1000, settled_micros=300, cost_basis="estimate")
        output = Path(os.environ.get("TRAVEL_TEST_ARTIFACTS", str(settings.BASE_DIR / ".local-run"))) / "management"
        output.mkdir(parents=True, exist_ok=True)
        run = subprocess.run([
            "node", str(Path(__file__).with_name("management_browser.cjs")), self.live_server_url,
            self.admin_user.username, TEST_PASSWORD, str(place.pk), str(original.version_no + 1),
            str(route.pk), "engineering_parameter", str(output),
        ], capture_output=True, encoding="utf-8", timeout=180)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue(json.loads(run.stdout.strip().splitlines()[-1])["passed"])
        latest = place.latest_version()
        self.assertEqual(latest.version_no, original.version_no + 1)
        self.assertEqual((latest.ticket_cents, latest.visit_duration_seconds), (4050, 5400))
        self.assertEqual(latest.open_windows, [[32400, 61200]])
        self.assertEqual(latest.closure_rules, {"weekday_closed": [1], "closed_dates": ["2026-12-25"]})
        original.refresh_from_db()
        self.assertEqual(original.ticket_cents, 0)
        self.assertEqual(CatalogState.current(), before_revision + 1)
        route.refresh_from_db()
        self.assertEqual(route.status, PublicStatus.HIDDEN)
        self.assertEqual(ReviewLog.objects.get(target_id=route.pk, actor=self.admin_user).reason, "浏览器审核：广告引流")
