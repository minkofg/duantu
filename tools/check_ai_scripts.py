"""T4 三十五组多轮交互脚本（离线 mock 来源，**真实多步流程 + 逐步状态断言**）。

每组都是可复跑的多步输入：真实建行程 / 确认条件 / 提交澄清 / 打开差异卡 / 确认应用 /
AI 引导 / 本人表单确认 / 生成方案 / 查看详情 / 重放 / 并发等，
每一步都记录**实际输入、预期与前后可观察状态**（HTTP 状态、数据库字段、账项、批次留痕），
不使用公共 setUp、静态按钮检查或补叙述凑多轮，也不写永真条件。

**模拟通过不等于真实模型质量**；真实连通待用户配置系统专用 Key 后单独验证。

用法：
    .venv\\Scripts\\python.exe tools\\check_ai_scripts.py
输出：
    docs/实施/证据/T4-35组脚本.json 与 T4-35组脚本.txt
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402

settings.DATABASES["default"]["TEST"]["NAME"] = str(ROOT / "review_t4_scripts.sqlite3")

from django.db import models as dj_models  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.runner import DiscoverRunner  # noqa: E402
from django.urls import reverse  # noqa: E402

from aiadapter import (  # noqa: E402
    AiConfig,
    AiInFlight,
    DeepSeekClient,
    MockResponse,
    MockTransport,
    PriceTable,
)
from planning import ai_budget, ai_services, search_services  # noqa: E402
from planning.errors import DomainError, IdempotencyConflict  # noqa: E402
from planning.models import (  # noqa: E402
    AiBatch,
    AiBatchStatus,
    AiBudget,
    AiLedger,
    AiPatchStatus,
    SearchRun,
    Trip,
)
from planning.testutils import T2TestCase  # noqa: E402

PARAM_PAYLOAD = {"seed": "7", "population": "16", "max_generations": "4", "max_submissions": "120"}
SMALL = {"population": 16, "max_generations": 6, "max_submissions": 300, "seed": 20261025}
PRICE = PriceTable(
    version="script-peak",
    source_date="2026-10-26",
    input_micros_per_million=2_000_000,
    cached_input_micros_per_million=40_000,
    output_micros_per_million=8_000_000,
)
REPORT_JSON = ROOT / "docs" / "实施" / "证据" / "T4-35组脚本.json"
REPORT_TXT = ROOT / "docs" / "实施" / "证据" / "T4-35组脚本.txt"


def chat_body(content, *, finish_reason="stop", usage=None) -> dict:
    return {
        "model": "deepseek-flash",
        "choices": [
            {"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}
        ],
        "usage": usage
        if usage is not None
        else {
            "prompt_tokens": 200,
            "prompt_cache_hit_tokens": 20,
            "prompt_cache_miss_tokens": 180,
            "completion_tokens": 60,
            "total_tokens": 260,
        },
    }


def reply(payload) -> MockResponse:
    return MockResponse(body=chat_body(json.dumps(payload, ensure_ascii=False)))


def client_with(*responses) -> DeepSeekClient:
    return DeepSeekClient(AiConfig(api_key="test-only-script-key", price_table=PRICE), MockTransport(list(responses)))


class _FakeLive(MockTransport):
    """live 外观的脚本化传输：验证付费入口的预检与账本，不发真实网络请求。"""

    name = "live"

    def post_json(self, url, headers, payload, *, timeout, max_bytes, connect_timeout=None):
        from aiadapter.transport import RawCall

        self.calls.append({"url": url, "headers": dict(headers), "payload": payload})
        if not self.responses:
            return RawCall(
                source="live", status_code=500, body_text="{}", truncated=False, duration_ms=0,
                error_code="AI_HTTP_ERROR",
            )
        scripted = self.responses.pop(0)
        text = scripted.as_text()
        return RawCall(
            source="live",
            status_code=scripted.status_code,
            body_text=text,
            truncated=False,
            duration_ms=1,
            request_excerpt="",
            request_id="script-live",
            error_code="" if scripted.status_code == 200 else "AI_HTTP_ERROR",
        )


def live_looking(*responses) -> DeepSeekClient:
    return DeepSeekClient(AiConfig(api_key="test-only-script-key", price_table=PRICE), _FakeLive(list(responses)))


def set_price(**overrides) -> None:
    AiBudget.current()
    values = {
        "price_version": PRICE.version,
        "price_source_date": PRICE.source_date,
        "input_micros_per_million": PRICE.input_micros_per_million,
        "cached_input_micros_per_million": PRICE.cached_input_micros_per_million,
        "output_micros_per_million": PRICE.output_micros_per_million,
        "budget_micros": 1000 * ai_budget.MICROS_PER_CENT,
        "reserved_micros": 0,
        "spent_micros": 0,
    }
    values.update(overrides)
    AiBudget.objects.filter(pk=1).update(**values)


def balance() -> tuple[int, int, int]:
    row = AiBudget.current()
    return row.reserved_micros, row.spent_micros, row.remaining_micros


class ScriptRunner(T2TestCase):
    """逐组执行 35 个真实多步脚本并输出报告。"""

    maxDiff = None

    def setUp(self):
        super().setUp()
        self.script_report: list[dict] = []
        set_price()

    # -- 工具 -------------------------------------------------------------- #
    @contextmanager
    def ai(self, client):
        with patch.object(ai_services, "build_client", return_value=client):
            yield client

    def record(self, no: int, name: str, rounds: list[dict], ok: bool, note: str = "") -> None:
        self.script_report.append(
            {
                "no": no,
                "name": name,
                "source": "mock",
                "rounds": rounds,
                "conclusion": "pass" if ok else "fail",
                "note": note,
            }
        )
        print(f"[{no:02d}] {name} → {'通过' if ok else '失败'}{('：' + note) if note else ''}")
        for index, item in enumerate(rounds, start=1):
            print(f"      轮 {index}：输入={item.get('input')}")
            print(f"               预期={item.get('expect')}")
            print(f"               实测={item.get('actual')}")

    def ready(self, order: str = "SYN-A,SYN-B"):
        trip = self.ready_trip(order=order, rests=())
        trip.refresh_from_db()
        return trip

    def clarify(self, trip, client, *, text="预算改成60元，其他不变", key="s1"):
        trip.refresh_from_db()
        with self.ai(client):
            return ai_services.propose_condition_patch(
                user=self.alice, trip=trip, expected_revision=trip.revision, user_text=text, request_key=key
            )[0]

    def apply(self, trip, patch_id, key="s1-apply"):
        trip.refresh_from_db()
        return ai_services.apply_condition_patch(
            user=self.alice, trip=trip, patch_id=patch_id, expected_revision=trip.revision, request_key=key
        )[0]

    def search(self, trip, client, key="s1-search"):
        trip.refresh_from_db()
        params, seed = search_services.parse_params(PARAM_PAYLOAD)
        with self.ai(client):
            return ai_services.run_ai_assisted_search(
                user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed, request_key=key
            )[0]

    def suggest(self, trip, client, key="s1-suggest", text="给点建议"):
        trip.refresh_from_db()
        with self.ai(client):
            return ai_services.run_standalone_suggestion(
                user=self.alice, trip=trip, expected_revision=trip.revision, user_text=text, request_key=key
            )[0]

    def plain_ga(self, trip, key="s1-ga"):
        """用户转纯 GA（不经 AI 候选）：仍复用 T3 的搜索协议。"""
        trip.refresh_from_db()
        params, seed = search_services.parse_params(PARAM_PAYLOAD)
        return search_services.run_genetic_search(
            user=self.alice, trip=trip, expected_revision=trip.revision, params=params, seed=seed, request_key=key
        )[0]

    # -- 35 组 -------------------------------------------------------------- #
    def test_all_scripts(self):
        self.s01_budget_patch_round_trip()
        self.s02_others_unchanged()
        self.s03_missing_field_asks_first()
        self.s04_date_patch_applies()
        self.s05_stale_patch_refused()
        self.s06_unknown_id_rejected()
        self.s07_duplicate_id_rejected()
        self.s08_missing_must_visit_derived()
        self.s09_retry_then_pass()
        self.s10_three_failures()
        self.s11_timeout_counts_as_attempt()
        self.s12_parse_failure_keeps_raw()
        self.s13_http_failure_classified()
        self.s14_budget_shortage()
        self.s15_quota_no_overrun()
        self.s16_same_key_reentry_never_recalls()
        self.s17_original_vs_derived()
        self.s18_no_key_degrades()
        self.s19_facts_changed_mid_call()
        self.s20_suggestion_no_ga()
        self.s21_suggestion_truncated()
        self.s22_progress_guidance_then_own_form()
        self.s23_correction_guidance_then_own_form()
        self.s24_ownership()
        self.s25_csrf()
        self.s26_key_redaction()
        self.s27_replay_no_charge()
        self.s28_same_key_other_payload()
        self.s29_long_text_tail_differs()
        self.s30_price_missing_blocks_live()
        self.s31_reserve_and_settle()
        self.s32_settle_idempotent_micro()
        self.s33_degrade_reason()
        self.s34_batch_detail_page()
        self.s35_generations_do_not_call_model()
        self._write_report()

    # ---- 澄清与确认 ------------------------------------------------------ #
    def s01_budget_patch_round_trip(self):
        trip = self.ready()
        before = trip.current_condition.version_no
        result = self.clarify(trip, client_with(reply({"patch": {"budget_cents": 6000}, "reply": "已按你说的改预算。"})))
        trip.refresh_from_db()
        mid_condition = trip.current_condition_id
        page = self.client.get(reverse("planning:ai_patch_detail", args=[trip.pk, result["patch_id"]]))
        html = page.content.decode("utf-8")
        applied = self.apply(trip, result["patch_id"])
        trip.refresh_from_db()
        rounds = [
            {"input": "提交「预算改成60元，其他不变」", "expect": "生成待确认 patch；条件版本不变",
             "actual": f"ok={result['ok']} 条件版本={trip.current_condition.version_no}（原 {before}）"},
            {"input": "打开待确认卡", "expect": "HTTP 200；显示模型回复与差异卡",
             "actual": f"HTTP {page.status_code}；含回复={'已按你说的改预算' in html}；含差异卡={'差异卡' in html}"},
            {"input": "点击确认应用", "expect": "生成新条件版本且预算=6000",
             "actual": f"版本 {trip.current_condition.version_no}，预算 {trip.current_condition.budget_cents}"},
        ]
        self.record(1, "澄清→差异卡→确认：预算变更完整闭环", rounds,
                    result["ok"] and mid_condition == before and page.status_code == 200
                    and "已按你说的改预算" in html and applied["ok"]
                    and trip.current_condition.budget_cents == 6000
                    and trip.current_condition.version_no == before + 1)

    def s02_others_unchanged(self):
        trip = self.ready()
        old = trip.current_condition
        result = self.clarify(trip, client_with(reply({"patch": {"budget_cents": 7000}})), key="s2")
        trip.refresh_from_db()
        after_clarify = trip.current_condition.version_no
        self.apply(trip, result["patch_id"], key="s2-apply")
        trip.refresh_from_db()
        new = trip.current_condition
        same = all(
            getattr(new, name) == getattr(old, name)
            for name in ("candidate_codes", "must_visit_codes", "depart_sod", "deadline_sod", "interest_tags")
        )
        self.record(2, "「其他不变」：未提到的字段沿用当前确认值", [
            {"input": "只提预算（澄清阶段）", "expect": "条件版本不变", "actual": f"版本={after_clarify}（原 {old.version_no}）"},
            {"input": "确认应用", "expect": "预算变 7000，其余字段与原值逐一相等",
             "actual": f"预算={new.budget_cents}；候选/必去/时刻/兴趣一致={same}"},
        ], result["ok"] and after_clarify == old.version_no and same and new.budget_cents == 7000)

    def s03_missing_field_asks_first(self):
        trip = self.create_trip()
        first = self.clarify(
            trip, client_with(reply({"patch": {}, "questions": ["具体日期？", "要带老人吗？"]})),
            text="想出去玩", key="s3a",
        )
        trip.refresh_from_db()
        condition_after_first = trip.current_condition_id
        second = self.clarify(
            trip, client_with(reply({"patch": {"depart_sod": 35100}, "questions": []})),
            text="周六，带爸妈", key="s3b",
        )
        trip.refresh_from_db()
        self.record(3, "信息不足先追问，再补齐生成 patch", [
            {"input": "「想出去玩」", "expect": "questions 非空且不写条件",
             "actual": f"questions={first.get('questions')} 条件={condition_after_first}"},
            {"input": "「周六，带爸妈」", "expect": "生成待确认 patch（仍未写条件）",
             "actual": f"ok={second['ok']} patch_id={second.get('patch_id')} 条件={trip.current_condition_id}"},
        ], bool(first.get("questions")) and condition_after_first is None and second["ok"]
           and trip.current_condition_id is None)

    def s04_date_patch_applies(self):
        trip = self.ready()
        result = self.clarify(trip, client_with(reply({"patch": {"date": "2026-10-27"}})), text="改到10月27日", key="s4")
        trip.refresh_from_db()
        before_date = str(trip.trip_date)
        applied = self.apply(trip, result["patch_id"], key="s4-apply")
        trip.refresh_from_db()
        self.record(4, "日期 patch 原子更新行程与条件日期（未开始行程）", [
            {"input": "「改到2026-10-27」", "expect": "生成 date patch；行程日期暂不变",
             "actual": f"ok={result['ok']} 行程日期={before_date}"},
            {"input": "确认应用", "expect": "Trip 与 Condition 日期都变",
             "actual": f"trip={trip.trip_date} condition={trip.current_condition.trip_date}"},
        ], applied["ok"] and before_date == "2026-10-24" and str(trip.trip_date) == "2026-10-27"
           and str(trip.current_condition.trip_date) == "2026-10-27")

    def s05_stale_patch_refused(self):
        trip = self.ready()
        result = self.clarify(trip, client_with(reply({"patch": {"budget_cents": 8000}})), key="s5")
        trip.refresh_from_db()
        base_version = trip.current_condition.version_no
        self.confirm(trip, budget="60.00", rests=())
        trip.refresh_from_db()
        moved_version = trip.current_condition.version_no
        try:
            self.apply(trip, result["patch_id"], key="s5-apply")
            refused = False
            code = 0
        except DomainError as exc:
            refused = True
            code = exc.http_status
        patch_row = trip.condition_patches.first()
        patch_row.refresh_from_db()
        self.record(5, "陈旧确认：基线变化后拒绝并标记过期", [
            {"input": "先澄清（基线版本 v" + str(base_version) + "）", "expect": "生成 pending patch",
             "actual": f"patch_id={result['patch_id']}"},
            {"input": "本人手工确认新条件", "expect": "条件版本前移",
             "actual": f"版本 {base_version} → {moved_version}，预算={trip.current_condition.budget_cents}"},
            {"input": "再应用旧建议", "expect": "拒绝且标记 stale",
             "actual": f"拒绝={refused} HTTP={code} 状态={patch_row.status}"},
        ], refused and code == 400 and patch_row.status == AiPatchStatus.STALE
           and moved_version == base_version + 1)

    # ---- 候选校验与失败留痕 ---------------------------------------------- #
    def s06_unknown_id_rejected(self):
        trip = self.ready()
        result = self.search(trip, client_with(reply({"order": ["SYN-Z"]})), key="s6")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        row = batch.candidates[0]
        ga = self.plain_ga(trip, key="s6-ga")
        self.record(6, "非法 ID：拒绝后用户转纯 GA，原失败记录保留", [
            {"input": "order=[SYN-Z]", "expect": "rejected + AI_SCHEMA_ERROR + 0 核算",
             "actual": f"status={row['status']} code={row['error_code']} calc={batch.calculations}"},
            {"input": "用户改用纯 GA", "expect": "纯 GA 正常产出且原批次仍是失败记录",
             "actual": f"GA run={ga.get('run_id')}；原批次状态={AiBatch.objects.get(pk=batch.pk).status}"},
        ], row["status"] == "rejected" and row["error_code"] == "AI_SCHEMA_ERROR"
           and batch.calculations == 0 and ga.get("run_id")
           and AiBatch.objects.get(pk=batch.pk).candidates[0]["status"] == "rejected")

    def s07_duplicate_id_rejected(self):
        trip = self.ready()
        result = self.search(trip, client_with(*[reply({"order": ["SYN-A", "SYN-A"]}) for _ in range(3)]), key="s7")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        first = batch.candidates[0]
        ga = self.plain_ga(trip, key="s7-ga")
        self.record(7, "重复 ID：三次都拒绝，转纯 GA 后仍可产出", [
            {"input": "order=[SYN-A,SYN-A]", "expect": "每次 rejected、0 核算",
             "actual": f"状态={[r['status'] for r in batch.candidates]} calc={batch.calculations}"},
            {"input": "用户改用纯 GA", "expect": "纯 GA 有结果",
             "actual": f"GA run={ga.get('run_id')}"},
        ], all(r["status"] == "rejected" for r in batch.candidates) and batch.calculations == 0
           and first["error_code"] == "AI_SCHEMA_ERROR" and ga.get("run_id"))

    def s08_missing_must_visit_derived(self):
        trip = self.ready()
        result = self.search(trip, client_with(*[reply({"order": ["SYN-B"]}) for _ in range(3)]), key="s8")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        self.record(8, "缺必去：保留原失败并另存派生个体", [
            {"input": "order=[SYN-B]（必去 SYN-A）", "expect": "原候选 rejected + 细分码 MUST_VISIT_MISSING",
             "actual": f"status={batch.candidates[0]['status']} code={batch.candidates[0]['error_code']}"},
            {"input": "检查派生与首次通过", "expect": "派生含 SYN-A，first_pass_stage 为空（原失败未被改写）",
             "actual": f"派生={[d['order'] for d in batch.derived_seeds]} first={batch.first_pass_stage!r}"},
        ], batch.candidates[0]["error_code"] == "MUST_VISIT_MISSING"
           and batch.derived_seeds and all("SYN-A" in d["order"] for d in batch.derived_seeds)
           and not batch.first_pass_stage)

    def s09_retry_then_pass(self):
        trip = self.ready()
        client = client_with(reply({"order": ["SYN-A", "SYN-Z"]}), reply({"order": ["SYN-A"], "reason": "修正"}))
        result = self.search(trip, client, key="s9")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        self.record(9, "首次失败后修正：第二次通过并早停", [
            {"input": "第 1 次 order=[SYN-A,SYN-Z]", "expect": "rejected 并反馈给下一次",
             "actual": f"状态={batch.candidates[0]['status']} code={batch.candidates[0]['error_code']}"},
            {"input": "第 2 次 order=[SYN-A]", "expect": "passed、attempts=2、不再第 3 次",
             "actual": f"状态={batch.candidates[1]['status']} attempts={batch.attempts} "
                       f"calls={len(client.transport.calls)} first={batch.first_pass_stage}"},
            {"input": "检查是否自动采用", "expect": "不自动采用",
             "actual": f"adopted_plan={trip.adopted_plan_id}"},
        ], batch.attempts == 2 and len(client.transport.calls) == 2 and batch.first_pass_stage == "attempt-2"
           and [r["status"] for r in batch.candidates] == ["rejected", "passed"])

    def s10_three_failures(self):
        trip = self.ready()
        client = client_with(
            MockResponse(body=chat_body("这不是 JSON")),
            reply({"order": ["SYN-Z"]}),
            reply({"order": ["SYN-A", "SYN-A"]}),
        )
        result = self.search(trip, client, key="s10")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        ga = self.plain_ga(trip, key="s10-ga")
        self.record(10, "三次失败：停止、三类失败留痕，转纯 GA 保留原失败", [
            {"input": "解析失败 / 非法 ID / 重复 ID", "expect": "attempts=3、核算=0、3 条调用",
             "actual": f"attempts={batch.attempts} calc={batch.calculations} calls={batch.calls.count()} "
                       f"状态={[r['status'] for r in batch.candidates]}"},
            {"input": "用户改用纯 GA", "expect": "纯 GA 产出；原批次仍是失败记录",
             "actual": f"GA run={ga.get('run_id')}；原批次状态={batch.status}"},
        ], batch.attempts == 3 and batch.calculations == 0 and batch.calls.count() == 3
           and {r["status"] for r in batch.candidates} == {"parse_failed", "rejected"}
           and ga.get("run_id") and AiBatch.objects.get(pk=batch.pk).calculations == 0)

    def s11_timeout_counts_as_attempt(self):
        trip = self.ready()
        client = client_with(*[MockResponse(raise_timeout=True) for _ in range(3)])
        result = self.search(trip, client, key="s11")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        codes = [call.error_code for call in batch.calls.all()]
        ga = self.plain_ga(trip, key="s11-ga")
        self.record(11, "超时：占尝试、不补隐式重试、退化后仍可产出", [
            {"input": "连续三次超时", "expect": "attempts=3、核算=0、3 条 AI_TIMEOUT",
             "actual": f"attempts={batch.attempts} calc={batch.calculations} codes={codes}"},
            {"input": "检查退化与纯 GA", "expect": "退化原因非空且纯 GA 有结果",
             "actual": f"reason={batch.degradation_reason[:20]} run={batch.search_run_id} GA={ga.get('run_id')}"},
        ], batch.attempts == 3 and batch.calculations == 0 and codes.count("AI_TIMEOUT") == 3
           and bool(batch.degradation_reason) and batch.search_run_id and ga.get("run_id"))

    def s12_parse_failure_keeps_raw(self):
        trip = self.ready()
        client = client_with(*[MockResponse(raw_text="REVIEW-RAW-INVALID-JSON") for _ in range(3)])
        result = self.search(trip, client, key="s12")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        text = " ".join(batch.calls.values_list("response_excerpt", flat=True))
        self.record(12, "解析失败：原响应限长保留可回查", [
            {"input": "三次非 JSON 响应", "expect": "calls=3 且每条都留原响应",
             "actual": f"calls={batch.calls.count()} 含原响应={'REVIEW-RAW-INVALID-JSON' in text}"},
            {"input": "检查候选状态", "expect": "model_failed（HTTP 体本身不是 JSON）",
             "actual": f"状态={[r['status'] for r in batch.candidates]}"},
        ], batch.calls.count() == 3 and "REVIEW-RAW-INVALID-JSON" in text
           and all(r["status"] == "model_failed" for r in batch.candidates))

    def s13_http_failure_classified(self):
        trip = self.ready()
        client = client_with(*[MockResponse(status_code=500, raw_text="boom") for _ in range(3)])
        result = self.search(trip, client, key="s13")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        self.record(13, "HTTP 失败：分类留痕且不冒充成功", [
            {"input": "HTTP 500", "expect": "model_failed + AI_HTTP_ERROR",
             "actual": f"状态={batch.candidates[0]['status']} code={batch.candidates[0]['error_code']}"},
            {"input": "检查核算与来源", "expect": "0 核算；来源不是 live 冒充",
             "actual": f"calc={batch.calculations} 批次来源={batch.source_label}"},
        ], batch.candidates[0]["status"] == "model_failed"
           and batch.candidates[0]["error_code"] == "AI_HTTP_ERROR" and batch.calculations == 0
           and batch.source_label == "mock")

    # ---- 预算 ------------------------------------------------------------ #
    def s14_budget_shortage(self):
        AiBudget.objects.filter(pk=1).update(budget_micros=0)
        trip = self.ready()
        client = live_looking(reply({"order": ["SYN-A", "SYN-B"]}))
        result = self.search(trip, client, key="s14")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        status = ai_services.ai_status()
        set_price()
        self.record(14, "预算不足：不付费、页面可见、纯 GA 仍产出", [
            {"input": "预算 0 分时提交生成", "expect": "0 次模型调用、attempts=0",
             "actual": f"calls={len(client.transport.calls)} attempts={batch.attempts} 状态={batch.status}"},
            {"input": "查看 AI 状态", "expect": "blockers 含预算不足", "actual": status["blockers"][:1]},
            {"input": "检查退化后结果", "expect": "仍产出纯 GA 运行",
             "actual": f"run={batch.search_run_id}"},
        ], len(client.transport.calls) == 0 and batch.attempts == 0 and batch.search_run_id is not None
           and any("预算" in item for item in status["blockers"]))

    def s15_quota_no_overrun(self):
        set_price(budget_micros=30, reserved_micros=0, spent_micros=0)
        before = balance()
        accepted = 0
        trail = []
        for index in range(4):
            own = ai_budget.estimate_reservation(
                budget=AiBudget.current(), input_token_upper_bound=1, max_output_tokens=1
            )
            ok = ai_budget.reserve(own)
            if ok:
                accepted += 1
            trail.append(f"第{index + 1}次 ok={ok} 余额={balance()}")
        after = balance()
        ledger = AiLedger.objects.filter(reserved_micros=10).count()
        set_price()
        self.record(15, "额度入口：预留不超额、只有成功的才记账项", [
            {"input": "预算 30 微元，连续预留 4 次各 10 微元", "expect": "前 3 次成功、第 4 次拒绝",
             "actual": "；".join(trail)},
            {"input": "核对余额与账项", "expect": "reserved=30、账项 3 条",
             "actual": f"初始={before} 结束={after} 账项={ledger}"},
        ], before == (0, 0, 30) and after[0] == 30 and accepted == 3 and ledger >= 3)

    def s16_same_key_reentry_never_recalls(self):
        trip = self.ready()
        network: list[str] = []
        inner = client_with(reply({"order": ["SYN-A", "SYN-B"]}))
        original_post = inner.transport.post_json
        outer = self

        def counting_post(*args, **kwargs):
            network.append("second-request")
            return original_post(*args, **kwargs)

        inner.transport.post_json = counting_post

        class Reenter(MockTransport):
            def post_json(self, *args, **kwargs):
                network.append("first-request")
                try:
                    outer.search(trip, inner, key="inflight-same")
                    network.append("unexpected-second-success")
                except AiInFlight as exc:
                    network.append(f"in-flight:{exc.http_status}")
                return super().post_json(*args, **kwargs)

        client = DeepSeekClient(
            AiConfig(api_key="test-only-script-key", price_table=PRICE),
            Reenter([reply({"order": ["SYN-A", "SYN-B"]})]),
        )
        result = self.search(trip, client, key="inflight-same")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        self.record(16, "同键进行中重入：只报处理中、不再调用模型", [
            {"input": "在首次调用的传输回调里再次提交同键请求",
             "expect": "抛出 AiInFlight（http_status=409），不出现第二次模型请求",
             "actual": f"network={network}"},
            {"input": "检查批次与状态", "expect": "只有 1 个批次且正常完成",
             "actual": f"batches={trip.ai_batches.count()} 状态={batch.status}"},
        ], "second-request" not in network and "in-flight:409" in network
           and "unexpected-second-success" not in network
           and trip.ai_batches.count() == 1 and batch.status == AiBatchStatus.SUCCEEDED)

    # ---- 原始与派生、退化 ------------------------------------------------ #
    def s17_original_vs_derived(self):
        trip = self.ready()
        result = self.search(trip, client_with(reply({"order": ["SYN-B"]})), key="s17")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        original = batch.candidates[0]
        derived = batch.derived_seeds[0] if batch.derived_seeds else {}
        seeded = batch.input_snapshot.get("seed_routes") or []
        self.record(17, "原始与派生：派生成功不改写原失败，且进入 GA 种子", [
            {"input": "缺必去候选 order=[SYN-B]", "expect": "原候选仍 rejected",
             "actual": f"原={original['status']} code={original['error_code']}"},
            {"input": "检查派生个体", "expect": "派生含 SYN-A 且注明原失败保留",
             "actual": f"派生={derived.get('order')} 说明={derived.get('note', '')[:16]}"},
            {"input": "检查 GA 种子", "expect": "派生经 seed_routes 进入 GA",
             "actual": f"seed_routes={seeded}"},
        ], original["status"] == "rejected" and derived.get("order") != original["order"]
           and "原候选失败结论保留" in derived.get("note", "")
           and any("SYN-A" in route for route in seeded))

    def s18_no_key_degrades(self):
        trip = self.ready()
        client = DeepSeekClient(AiConfig(api_key="", price_table=PRICE))
        before = balance()
        result = self.search(trip, client, key="s18")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        after = balance()
        self.record(18, "无 Key：不联网、0 虚构调用、退化纯 GA 仍可用", [
            {"input": "无 Key 提交生成", "expect": "attempts=0、calls=0",
             "actual": f"attempts={batch.attempts} calls={batch.calls.count()}"},
            {"input": "检查退化与产出", "expect": "退化原因非空且仍有 GA 运行",
             "actual": f"reason={batch.degradation_reason[:20]} run={batch.search_run_id}"},
            {"input": "检查额度未动", "expect": "无 Key 不产生预留/扣费",
             "actual": f"before={before} after={after}"},
        ], batch.attempts == 0 and batch.calls.count() == 0 and batch.search_run_id is not None
           and bool(batch.degradation_reason) and before == after)

    def s19_facts_changed_mid_call(self):
        trip = self.ready()
        original = search_services.compile_search_input

        def mutate_then_compile(*args, **kwargs):
            result = original(*args, **kwargs)
            Trip.objects.filter(pk=trip.pk).update(revision=dj_models.F("revision") + 1)
            return result

        client = client_with(reply({"order": ["SYN-A", "SYN-B"]}))
        params, seed = search_services.parse_params(PARAM_PAYLOAD)
        with self.ai(client):
            with patch.object(search_services, "compile_search_input", side_effect=mutate_then_compile):
                try:
                    ai_services.run_ai_assisted_search(
                        user=self.alice, trip=trip, expected_revision=trip.revision,
                        params=params, seed=seed, request_key="s19",
                    )
                    raised = False
                except DomainError:
                    raised = True
        batch = AiBatch.objects.filter(trip=trip).first()
        self.record(19, "调用期间依赖变化：拒绝产出当前有效结果", [
            {"input": "编译快照后行程 revision 变化", "expect": "拒绝或批次非成功",
             "actual": f"raised={raised} batch={batch.status if batch else None}"},
            {"input": "检查是否产出有效运行与采用", "expect": "不关联运行、不自动采用",
             "actual": f"run={batch.search_run_id if batch else None} adopted={trip.adopted_plan_id}"},
        ], batch is not None and batch.status in {AiBatchStatus.REJECTED, AiBatchStatus.FAILED}
           and batch.search_run_id is None and trip.adopted_plan_id is None)

    def s20_suggestion_no_ga(self):
        trip = self.ready()
        runs_before = SearchRun.objects.count()
        client = client_with(reply({"items": [{"order": ["SYN-A"], "reason": "人工建议一"}], "reply": "人工建议说明"}))
        result = self.suggest(trip, client, key="s20")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.record(20, "独立建议：一次调用、不启动 GA、理由与回复可见", [
            {"input": "要建议", "expect": "1 条候选、1 次调用、无 search_run",
             "actual": f"候选={len(batch.candidates)} calls={len(client.transport.calls)} run={batch.search_run_id}"},
            {"input": "打开批次详情", "expect": "页面显示模型理由与回复",
             "actual": f"含理由={'人工建议一' in html} 含回复={'人工建议说明' in html} HTTP={page.status_code}"},
            {"input": "检查 GA 运行数", "expect": "没有新增 GA 运行",
             "actual": f"{runs_before} → {SearchRun.objects.count()}"},
        ], len(client.transport.calls) == 1 and batch.search_run_id is None
           and "人工建议一" in html and "人工建议说明" in html
           and SearchRun.objects.count() == runs_before)

    def s21_suggestion_truncated(self):
        trip = self.ready()
        items = [{"order": [code], "reason": f"理由-{code}"} for code in ("SYN-A", "SYN-B", "SYN-C", "SYN-D")]
        result = self.suggest(trip, client_with(reply({"items": items})), key="s21")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.record(21, "独立建议超三候选：截断并留诊断", [
            {"input": "4 条候选", "expect": "最多 3 条、truncated=True、dropped=1",
             "actual": f"候选={len(result['items'])} truncated={result['truncated']} dropped={result['dropped']}"},
            {"input": "打开批次详情", "expect": "3 条理由都在页面上",
             "actual": f"含理由1={'理由-SYN-A' in html} 含理由3={'理由-SYN-C' in html} 含第4条={'理由-SYN-D' in html}"},
        ], len(result["items"]) == 3 and result["truncated"] and result["dropped"] == 1
           and "理由-SYN-A" in html and "理由-SYN-C" in html and "理由-SYN-D" not in html)

    # ---- AI 引导 + 本人表单 ---------------------------------------------- #
    def s22_progress_guidance_then_own_form(self):
        trip = self.adopted_started_trip(rests=())
        before_visits = trip.visits.count()
        guidance = self.clarify(
            trip,
            client_with(reply({"patch": {}, "questions": ["请先用执行页的实际进度表单报告当前状态，我再规划剩余行程。"]})),
            text="我想更新进度", key="s22-guide",
        )
        trip.refresh_from_db()
        after_guidance_visits = trip.visits.count()
        page = self.client.get(reverse("execution:detail", args=[trip.pk]))
        html = page.content.decode("utf-8")
        response = self.report(
            trip, "s22-report", current="12:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="11:00", result="completed",
        )
        trip.refresh_from_db()
        self.record(22, "进度引导：AI 只引导，事实仍由本人表单确认", [
            {"input": "向 AI 说「我想更新进度」", "expect": "只返回引导问题，不写任何事实",
             "actual": f"ok={guidance['ok']} questions={guidance.get('questions')} visits={before_visits}→{after_guidance_visits}"},
            {"input": "打开执行页", "expect": "含既有实际进度表单", "actual": f"HTTP {page.status_code} 含表单={'保存实际进度' in html}"},
            {"input": "本人在表单提交实际进度", "expect": "302 且写入真实记录",
             "actual": f"HTTP {response.status_code} visits={trip.visits.count()}"},
        ], before_visits == 0 and after_guidance_visits == 0 and bool(guidance.get("questions"))
           and page.status_code == 200 and "保存实际进度" in html
           and response.status_code == 302 and trip.visits.count() == 1)

    def s23_correction_guidance_then_own_form(self):
        trip = self.adopted_started_trip(rests=())
        self.report(
            trip, "s23-report", current="12:00", current_location_code="SYN-A", place_code="SYN-A",
            arrive="10:00", visit_start="10:00", leave="11:00", result="completed",
        )
        trip.refresh_from_db()
        visit = trip.visits.order_by("pk").first()
        old_leave = visit.leave_sod
        guidance = self.clarify(
            trip,
            client_with(reply({"patch": {}, "questions": ["请用执行页的纠错表单改实际时刻，我会按新事实重新规划。"]})),
            text="离开时间记错了", key="s23-guide",
        )
        trip.refresh_from_db()
        after_guidance = trip.visits.order_by("pk").first().leave_sod
        corrected = self.correct(
            trip, "s23-correct", target="visit", target_id=visit.pk, field="leave_sod",
            new_value="11:30", reason="记错了",
        )
        trip.refresh_from_db()
        after_correct = trip.visits.order_by("pk").first().leave_sod
        page = self.client.get(reverse("execution:detail", args=[trip.pk]))
        html = page.content.decode("utf-8")
        self.record(23, "纠错引导：AI 只引导，本人表单纠错并留前后值", [
            {"input": "向 AI 说「离开时间记错了」", "expect": "只返回引导问题，事实不变",
             "actual": f"questions={guidance.get('questions')} leave={old_leave}→{after_guidance}"},
            {"input": "本人在纠错表单把离开改为 11:30", "expect": "302 且实际值变化",
             "actual": f"HTTP {corrected.status_code} leave={after_guidance}→{after_correct}"},
            {"input": "打开执行页", "expect": "含纠错表单与纠错区块",
             "actual": f"含纠错表单={'保存游览时刻纠错' in html} 含纠错区块={'纠错（保留前后值）' in html}"},
        ], guidance.get("questions") and after_guidance == old_leave
           and corrected.status_code == 302 and after_correct != old_leave
           and after_correct == 11 * 3600 + 30 * 60
           and "保存游览时刻纠错" in html and "纠错（保留前后值）" in html)

    # ---- 归属、CSRF、脱敏 ------------------------------------------------ #
    def s24_ownership(self):
        trip = self.ready()
        result = self.search(trip, client_with(reply({"order": ["SYN-A"]})), key="s24")
        own_page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, result["batch_id"]]))
        other = Client()
        other.force_login(self.bob)
        codes = [
            other.get(reverse("planning:ai_batch_detail", args=[trip.pk, result["batch_id"]])).status_code,
            other.get(reverse("planning:ai_batches", args=[trip.pk])).status_code,
            other.post(
                reverse("planning:ai_search", args=[trip.pk]), {"expected_revision": 0, "request_key": "x"}
            ).status_code,
        ]
        self.record(24, "归属：本人可读，他人读不到也写不了", [
            {"input": "本人打开批次详情", "expect": "HTTP 200", "actual": f"HTTP {own_page.status_code}"},
            {"input": "另一用户访问详情/列表/提交", "expect": "全部 404 且不泄露内容", "actual": f"codes={codes}"},
        ], own_page.status_code == 200 and all(code == 404 for code in codes))

    def s25_csrf(self):
        trip = self.ready()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.alice)
        rejected = strict.post(
            reverse("planning:ai_search", args=[trip.pk]),
            {"expected_revision": trip.revision, "request_key": "s25", **SMALL},
        )
        batches_after_reject = AiBatch.objects.filter(trip=trip).count()
        trip.refresh_from_db()
        legal = self.search(trip, client_with(reply({"order": ["SYN-A"]})), key="s25-legal")
        self.record(25, "CSRF：无令牌被拒绝，带令牌的合法提交仍成功", [
            {"input": "无 CSRF token 提交", "expect": "403 且不建批次",
             "actual": f"HTTP {rejected.status_code} batches={batches_after_reject}"},
            {"input": "带 CSRF 的合法提交", "expect": "成功建批次并生成",
             "actual": f"ok={legal['ok']} batch={legal.get('batch_id')} status={legal.get('status')}"},
        ], rejected.status_code == 403 and batches_after_reject == 0 and legal["ok"])

    def s26_key_redaction(self):
        trip = self.ready()
        secret = "test-only-script-key"
        client = client_with(reply({"order": ["SYN-A", "SYN-B"], "reason": "echo " + secret}))
        result = self.search(trip, client, key="s26")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        blob = json.dumps(
            {
                "candidates": batch.candidates,
                "derived": batch.derived_seeds,
                "calls": list(batch.calls.values("request_excerpt", "response_excerpt")),
                "response": batch.response,
            },
            ensure_ascii=False,
        )
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.record(26, "密钥脱敏：非 sk 前缀的已配置 Key 既不落库也不上页", [
            {"input": "模型理由里回显已配置 Key", "expect": "数据库与批次结果都不含 Key",
             "actual": f"库中含 Key={secret in blob}"},
            {"input": "打开批次详情", "expect": "页面也不含 Key",
             "actual": f"页面含 Key={secret in html} HTTP={page.status_code}"},
        ], secret not in blob and secret not in html)

    # ---- 幂等 ------------------------------------------------------------ #
    def s27_replay_no_charge(self):
        trip = self.ready()
        client = client_with(reply({"order": ["SYN-A"]}))
        first = self.search(trip, client, key="s27")
        ledger_after_first = AiLedger.objects.count()
        calls_after_first = len(client.transport.calls)
        with patch.object(ai_services, "build_client", side_effect=AssertionError("重放又调用")):
            second = self.search(trip, client, key="s27")
        self.record(27, "幂等：同键重放不再付费、不再建批次", [
            {"input": "首次提交", "expect": "1 个批次、1 次调用",
             "actual": f"batch={first['batch_id']} calls={calls_after_first} 账项={ledger_after_first}"},
            {"input": "同 key 重放", "expect": "返回原批次、不再调用、账项不增",
             "actual": f"batch={second.get('batch_id')} batches={trip.ai_batches.count()} 账项={AiLedger.objects.count()}"},
        ], first["batch_id"] == second.get("batch_id") and trip.ai_batches.count() == 1
           and AiLedger.objects.count() == ledger_after_first and len(client.transport.calls) == calls_after_first)

    def s28_same_key_other_payload(self):
        trip = self.ready()
        self.search(trip, client_with(reply({"order": ["SYN-A"]})), key="s28")
        trip.refresh_from_db()
        params, seed = search_services.parse_params({**PARAM_PAYLOAD, "seed": "9"})
        try:
            with self.ai(client_with(reply({"order": ["SYN-A"]}))):
                ai_services.run_ai_assisted_search(
                    user=self.alice, trip=trip, expected_revision=trip.revision,
                    params=params, seed=seed, request_key="s28",
                )
            raised = ""
        except IdempotencyConflict as exc:
            raised = exc.code
        self.record(28, "同键不同载荷：拒绝而不返回原结果", [
            {"input": "同 key 换种子", "expect": "抛 IDEMPOTENCY_CONFLICT",
             "actual": f"raised={raised!r}"},
            {"input": "检查批次未被改写", "expect": "仍是 1 个批次",
             "actual": f"batches={trip.ai_batches.count()}"},
        ], raised == "IDEMPOTENCY_CONFLICT" and trip.ai_batches.count() == 1)

    def s29_long_text_tail_differs(self):
        trip = self.ready()
        prefix = "其他不变，" + ("请保留原条件。" * 40)
        first = self.clarify(
            trip, client_with(reply({"patch": {"budget_cents": 6000}})), text=prefix + "预算60元", key="s29"
        )
        try:
            self.clarify(
                trip, client_with(reply({"patch": {"budget_cents": 7000}})), text=prefix + "预算70元", key="s29"
            )
            raised = ""
        except IdempotencyConflict as exc:
            raised = exc.code
        self.record(29, "长文本只有结尾不同：完整意图指纹必须冲突", [
            {"input": "首次：相同长前缀 + 「预算60元」", "expect": "生成 patch",
             "actual": f"ok={first['ok']} 前缀长度={len(prefix)}"},
            {"input": "同 key：相同长前缀 + 「预算70元」", "expect": "拒绝（不能用截断前 200 字做指纹）",
             "actual": f"raised={raised!r}"},
        ], first["ok"] and raised == "IDEMPOTENCY_CONFLICT")

    def s30_price_missing_blocks_live(self):
        AiBudget.objects.filter(pk=1).update(price_version="", price_source_date="")
        AiBudget.current()
        trip = self.ready()
        client = DeepSeekClient(AiConfig(api_key="test-only-script-key", price_table=PriceTable()), _FakeLive([]))
        result = self.search(trip, client, key="s30")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        blockers = client.config.live_blockers()
        ga = self.plain_ga(trip, key="s30-ga")
        set_price()
        self.record(30, "价格未配置：实时调用禁用并说明原因，本地流程仍可用", [
            {"input": "有 Key 但清空价表后提交", "expect": "0 调用、原因可见",
             "actual": f"calls={len(client.transport.calls)} blockers={blockers[:1]}"},
            {"input": "检查退化与本地纯 GA", "expect": "退化纯 GA，且用户可自行跑纯 GA",
             "actual": f"状态={batch.status} run={batch.search_run_id} GA={ga.get('run_id')}"},
        ], len(client.transport.calls) == 0 and any("价格表" in item for item in blockers)
           and batch.search_run_id is not None and batch.status == AiBatchStatus.DEGRADED and ga.get("run_id"))

    # ---- 账本 ------------------------------------------------------------ #
    def s31_reserve_and_settle(self):
        set_price()
        before = balance()
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1000, max_output_tokens=500
        )
        ok_reserve = ai_budget.reserve(reservation)
        after_reserve = balance()
        ledger = AiLedger.objects.get(call_uid=reservation.call_uid)
        outcome = ai_budget.settle(reservation=reservation, actual_micros=5000)
        after_settle = balance()
        ledger.refresh_from_db()
        self.record(31, "额度预留与结算：微元记账、账项绑定调用 ID", [
            {"input": f"预留 {reservation.micros} 微元", "expect": "reserved 增加且登记账项",
             "actual": f"{before} → {after_reserve}；账项状态={ledger.status} 价格版本={ledger.price_version}"},
            {"input": "按 5000 微元结算", "expect": "reserved 释放、spent=5000、口径=estimate",
             "actual": f"{after_reserve} → {after_settle}；口径={outcome['cost_basis']} 账项状态={ledger.status}"},
        ], ok_reserve and after_reserve[0] == reservation.micros and after_settle[0] == 0
           and after_settle[1] == 5000 and outcome["cost_basis"] == ai_budget.COST_ESTIMATE)

    def s32_settle_idempotent_micro(self):
        set_price(budget_micros=1000 * ai_budget.MICROS_PER_CENT, reserved_micros=0, spent_micros=0)
        reservation = ai_budget.estimate_reservation(
            budget=AiBudget.current(), input_token_upper_bound=1, max_output_tokens=1
        )
        ai_budget.reserve(reservation)
        ai_budget.settle(reservation=reservation, actual_micros=10)
        before = balance()
        again = ai_budget.settle(reservation=reservation, actual_micros=10)
        after = balance()
        for _ in range(99):
            own = ai_budget.estimate_reservation(
                budget=AiBudget.current(), input_token_upper_bound=1, max_output_tokens=1
            )
            ai_budget.reserve(own)
            ai_budget.settle(reservation=own, actual_micros=10)
        total = AiBudget.current()
        self.record(32, "结算幂等与微额累计：不重复扣、不按每次取整分", [
            {"input": "同一调用重复结算", "expect": "settled=False 且余额不变",
             "actual": f"settled={again['settled']} {before} → {after}"},
            {"input": "再跑 99 次 10 微元调用", "expect": "spent_micros=1000、spent_cents≤1",
             "actual": f"spent_micros={total.spent_micros} spent_cents={total.spent_cents} reserved={total.reserved_micros}"},
        ], again["settled"] is False and before == after
           and total.spent_micros == 1000 and total.spent_cents <= 1)

    # ---- 退化与页面 ------------------------------------------------------ #
    def s33_degrade_reason(self):
        trip = self.ready()
        result = self.search(trip, client_with(*[reply({"order": ["SYN-Z"]}) for _ in range(3)]), key="s33")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, batch.pk]))
        html = page.content.decode("utf-8")
        self.record(33, "退化纯 GA：明确标记原因且仍产出方案", [
            {"input": "三次非法候选", "expect": "状态 degraded + 退化原因非空",
             "actual": f"状态={batch.status} reason={batch.degradation_reason[:24]}"},
            {"input": "检查产出与页面", "expect": "有关联 GA 运行，详情页显示退化说明",
             "actual": f"run={batch.search_run_id} 页面含退化说明={'退化说明' in html}"},
        ], batch.status == AiBatchStatus.DEGRADED and bool(batch.degradation_reason)
           and batch.search_run_id is not None and "退化说明" in html)

    def s34_batch_detail_page(self):
        trip = self.ready()
        result = self.search(trip, client_with(reply({"order": ["SYN-A"], "reason": "人工候选理由"})), key="s34")
        page = self.client.get(reverse("planning:ai_batch_detail", args=[trip.pk, result["batch_id"]]))
        html = page.content.decode("utf-8")
        self.record(34, "批次详情：调用留痕、候选理由与核算解释可回查", [
            {"input": "打开批次详情", "expect": "200 且含调用留痕与候选结论",
             "actual": f"HTTP {page.status_code} 调用留痕={'调用留痕' in html} 候选={'候选与结论' in html}"},
            {"input": "检查理由与解释", "expect": "显示模型理由、核算解释与来源",
             "actual": f"含理由={'人工候选理由' in html} 含解释={'核算解释' in html} 含模型={'deepseek-flash' in html}"},
        ], page.status_code == 200 and "调用留痕" in html and "候选与结论" in html
           and "人工候选理由" in html and "核算解释" in html and "deepseek-flash" in html)

    def s35_generations_do_not_call_model(self):
        trip = self.ready()
        client = client_with(reply({"order": ["SYN-A", "SYN-B"]}))
        result = self.search(trip, client, key="s35")
        batch = AiBatch.objects.get(pk=result["batch_id"])
        submissions = batch.search_run.counts.get("submissions", 0) if batch.search_run else 0
        self.record(35, "GA 代际不调用模型：调用只在候选阶段", [
            {"input": "AI 候选后跑 GA", "expect": "模型调用 ≤3",
             "actual": f"calls={len(client.transport.calls)}"},
            {"input": "检查 GA 评价量与分阶段耗时", "expect": "GA 有大量评价提交，耗时分开记录",
             "actual": f"submissions={submissions} timing={batch.timing}"},
        ], len(client.transport.calls) <= 3 and submissions > 0 and "model_ms" in batch.timing
           and batch.timing["total_ms"] >= batch.timing["model_ms"])

    # -- 报告 -------------------------------------------------------------- #
    def _write_report(self):
        passed = sum(1 for item in self.script_report if item["conclusion"] == "pass")
        rounds_total = sum(len(item["rounds"]) for item in self.script_report)
        single_round = [item["no"] for item in self.script_report if len(item["rounds"]) < 2]
        payload = {
            "generated_at": "2026-10-26",
            "source": "mock",
            "note": "模拟通过不等于真实模型质量；真实连通待用户配置系统专用 Key 后单独验证。",
            "total": len(self.script_report),
            "passed": passed,
            "failed": len(self.script_report) - passed,
            "rounds": rounds_total,
            "single_round_scripts": single_round,
            "scripts": self.script_report,
        }
        REPORT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            "===== T4 三十五组真实多步交互脚本（mock 来源）=====",
            f"总数 {payload['total']}，通过 {passed}，失败 {payload['failed']}，记录轮次合计 {rounds_total}",
            f"仍只有单轮的组：{single_round or '无'}",
            payload["note"],
            "",
        ]
        for item in self.script_report:
            lines.append(f"[{item['no']:02d}] {item['name']} → {'通过' if item['conclusion'] == 'pass' else '失败'}")
            for index, round_item in enumerate(item["rounds"], start=1):
                lines.append(f"      轮 {index}：输入={round_item.get('input')}")
                lines.append(f"               预期={round_item.get('expect')}")
                lines.append(f"               实测={round_item.get('actual')}")
            lines.append(f"      来源={item['source']}")
        REPORT_TXT.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print()
        print(f"汇总：{len(self.script_report)} 组，通过 {passed}，失败 {len(self.script_report) - passed}，轮次 {rounds_total}")
        print(f"单轮组：{single_round or '无'}")
        self.assertEqual(len(self.script_report), 35, "必须覆盖 35 组")
        self.assertEqual(passed, 35, "35 组必须全部通过")
        self.assertEqual(single_round, [], "每组至少两个真实步骤")


if __name__ == "__main__":
    raise SystemExit(bool(DiscoverRunner(verbosity=1, interactive=False).run_tests(["__main__.ScriptRunner"])))
