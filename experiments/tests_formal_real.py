"""真实模型适配（`RealAdapterProvider`）的定向测试。

全部用**测试配置 + MockTransport + 测试数据库**：不发真实请求、不读真实 Key、不写主库。
覆盖派发要求的六组行为：

1. 冻结请求原样传入（messages/requested_model/generation_params 进请求体）
2. model 与生成参数真实生效（payload 里的 model / max_tokens / temperature）
3. 合法响应与反馈（提供者被 `evaluate_candidates` 正常消费）
4. **已发送**的失败/超时：计一次尝试、保留原响应与错误，无隐式重试
5. 截断 `finish_reason`：不算完整候选，但保留响应与已知 usage
6. usage 缺失/矛盾 → 保留保守占用（不填 0）；预算 0 → 未发送、0 尝试、GA 可继续
7. 共享预算（不另开额度）与候选复用不重复占用；证据里不含测试 Key
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from django.test import TestCase

from aiadapter.client import DeepSeekClient
from aiadapter.config import AiConfig, PriceTable
from aiadapter.transport import MockResponse, MockTransport
from experiments import formal as formal_module
from experiments import runner as runner_module
from experiments import tasks as task_defs
from planning import ai_budget
from planning.models import AiBudget, AiLedger

TEST_KEY = "test-only-adapter-key-abc123"
TEST_PRICE = PriceTable(
    version="test-price-1",
    source_date="2026-10-30",
    input_micros_per_million=2_000_000,
    cached_input_micros_per_million=40_000,
    output_micros_per_million=8_000_000,
    source_note="测试价表（非官方）",
)


def test_config(**overrides) -> AiConfig:
    base = dict(
        model_id="deepseek-flash",
        api_key=TEST_KEY,
        price_table=TEST_PRICE,
        max_output_tokens=1024,
    )
    base.update(overrides)
    return AiConfig(**base)


def ok_body(*, order=("SYN-A", "SYN-B", "SYN-C"), model="deepseek-flash", usage=None, finish="stop") -> dict:
    return {
        "id": "chatcmpl-test",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps({"order": list(order)})},
                "finish_reason": finish,
            }
        ],
        "usage": usage
        if usage is not None
        else {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    }


def frozen_messages() -> list[dict]:
    return [
        {"role": "system", "content": "冻结系统提示-FROZEN"},
        {"role": "user", "content": "冻结用户模板-FROZEN"},
        {"role": "user", "content": '{"budget_cents": 10000}'},
    ]


class FakeLiveTransport(MockTransport):
    """把来源标成 `live` 的**本地**假传输：不联网，只用于验证口径与记录字段。"""

    name = "live"

    def post_json(self, url, headers, payload, *, timeout, max_bytes, connect_timeout=None):
        raw = super().post_json(
            url,
            headers,
            payload,
            timeout=timeout,
            max_bytes=max_bytes,
            connect_timeout=connect_timeout,
        )
        # 与真实传输一致：RawCall 的来源也标 live（避免同一请求出现两种来源口径）
        return replace(raw, source="live")


class RealAdapterCase(TestCase):
    """测试数据库：共享预算行就在测试库里，不动主库。"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t6_real_", dir=str(runner_module.ROOT)))
        self.addCleanup(shutil.rmtree, self.root, True)
        budget = AiBudget.current()
        # 共享预算：既有约 10 元额度（10 元 = 1000 分 = 10_000_000 微元）
        budget.budget_micros = 1000 * ai_budget.MICROS_PER_CENT
        budget.reserved_micros = 0
        budget.spent_micros = 0
        budget.price_version = TEST_PRICE.version
        budget.price_source_date = TEST_PRICE.source_date
        budget.input_micros_per_million = TEST_PRICE.input_micros_per_million
        budget.cached_input_micros_per_million = TEST_PRICE.cached_input_micros_per_million
        budget.output_micros_per_million = TEST_PRICE.output_micros_per_million
        budget.save()
        self.budget = budget

    def _provider(self, *responses: MockResponse, config: AiConfig | None = None):
        transport = MockTransport(list(responses))
        config = config or test_config()
        provider = formal_module.RealAdapterProvider(
            config=config, client=DeepSeekClient(config, transport=transport), price=TEST_PRICE
        )
        return provider, transport

    def _live_provider(self, *responses: MockResponse, config: AiConfig | None = None):
        """来源标为 live 的**本地**假传输（不联网），用于验证口径与记录字段。"""

        transport = FakeLiveTransport(list(responses))
        config = config or test_config()
        provider = formal_module.RealAdapterProvider(
            config=config, client=DeepSeekClient(config, transport=transport), price=TEST_PRICE
        )
        return provider, transport

    def _respond(self, provider, *, params=None, messages=None, model="frozen-model-x"):
        return provider.respond(
            task_id="T01-initial-baseline",
            stage=formal_module.CANDIDATE_STAGE,
            attempt=1,
            messages=messages or frozen_messages(),
            requested_model=model,
            generation_params=params if params is not None else {"temperature": 0.3, "max_tokens": 512},
        )

    def _records(self, batch_dir: Path) -> list[dict]:
        return formal_module.read_records(batch_dir / formal_module.RUNS_NAME)


class FrozenModelAndSourceTests(RealAdapterCase):
    """真实入口必须冻结/发送配置模型；来源口径按实际传输区分。"""

    def _fake_search(self, *_args, **_kwargs):
        from experiments.tests_formal import fake_search

        return fake_search()

    def test_self_check_freezes_config_model_and_sends_it(self):
        """API 路径：不显式给 model 时取配置 model 冻结并发送（不是脚本默认值）。"""

        provider, transport = self._provider(MockResponse(body=ok_body(model="deepseek-flash")))
        result = formal_module.self_check(
            out_root=self.root, limit=1, provider=provider, search=self._fake_search
        )
        step1 = formal_module.read_step1(Path(result["batch_dir"]))
        self.assertEqual(step1["model_request"]["requested_model"], "deepseek-flash")
        self.assertNotEqual(step1["model_request"]["requested_model"], "scripted-local-model")
        self.assertTrue(transport.calls, "真实提供者必须真的发出请求")
        for call in transport.calls:
            self.assertEqual(call["payload"]["model"], "deepseek-flash")

    def test_explicit_request_model_overrides_config(self):
        provider, transport = self._provider(MockResponse(body=ok_body(model="served-x")))
        result = formal_module.self_check(
            out_root=self.root,
            limit=1,
            provider=provider,
            request_model="override-model",
            search=self._fake_search,
        )
        step1 = formal_module.read_step1(Path(result["batch_dir"]))
        self.assertEqual(step1["model_request"]["requested_model"], "override-model")
        self.assertEqual(transport.calls[0]["payload"]["model"], "override-model")

    def test_cli_real_path_uses_injected_factory_and_freezes_config_model(self):
        """CLI 选 real：用注入的工厂（测试不读真实配置），冻结的仍是配置 model。"""

        from experiments.__main__ import _formal_selfcheck

        provider, transport = self._provider(MockResponse(body=ok_body(model="deepseek-flash")))
        result = _formal_selfcheck(
            limit=1,
            out=str(self.root),
            interrupt_after=None,
            fail_runs=None,
            provider_name="real",
            provider_factory=lambda: provider,
        )
        step1 = formal_module.read_step1(Path(result["batch_dir"]))
        self.assertEqual(step1["model_request"]["requested_model"], "deepseek-flash")
        self.assertEqual(transport.calls[0]["payload"]["model"], "deepseek-flash")

    def test_live_source_is_reported_as_real_not_as_local_double(self):
        """把传输标成 live（仍是本地假传输，不联网）：口径必须按实际来源报真实。"""

        provider, transport = self._live_provider(MockResponse(body=ok_body(model="deepseek-flash")))
        result = formal_module.self_check(
            out_root=self.root, limit=1, provider=provider, search=self._fake_search
        )
        summary = result["summary"]
        step2 = formal_module.read_step2(Path(result["batch_dir"]))
        self.assertTrue(step2)
        self.assertEqual(summary["source_counts"]["live"], len(step2), "每次实际传输都记 live")
        self.assertGreater(len(step2), 0)
        self.assertEqual(summary["source_counts"]["mock"], 0)
        self.assertIn("真实模型请求", summary["notice"])
        self.assertIn("合成资料", summary["notice"])
        self.assertNotIn("本地替身", summary["notice"])
        self.assertTrue(all(entry["source"] == "live" for entry in step2))
        report = (Path(result["batch_dir"]) / formal_module.REPORT_NAME).read_text(encoding="utf8")
        self.assertIn("live", report)

    def test_sent_failure_keeps_live_source(self):
        provider, transport = self._live_provider(
            MockResponse(status_code=500, body={"error": "boom"})
        )
        result = formal_module.self_check(
            out_root=self.root, limit=1, provider=provider, search=self._fake_search
        )
        summary = result["summary"]
        step2 = formal_module.read_step2(Path(result["batch_dir"]))
        self.assertTrue(step2)
        self.assertEqual(summary["source_counts"]["live"], len(step2), "已发送失败也要保留来源")
        self.assertTrue(all(entry["source"] == "live" for entry in step2))
        self.assertTrue(any(entry["status"] == "provider_error" for entry in step2))

    def test_all_blocked_batch_reports_not_sent(self):
        budget = AiBudget.current()
        budget.budget_micros = 0
        budget.save()
        provider, transport = self._provider(MockResponse(body=ok_body()))
        result = formal_module.self_check(
            out_root=self.root, limit=1, provider=provider, search=self._fake_search
        )
        summary = result["summary"]
        self.assertEqual(summary["source_counts"]["live"], 0)
        self.assertEqual(summary["source_counts"]["mock"], 0)
        self.assertIn("未发出任何模型请求", summary["notice"])
        self.assertEqual(transport.calls, [])


class ResponsePreservationTests(RealAdapterCase):
    """完整保留收到的响应；已知 usage/model 必须真实传播，缺失不伪造。"""

    def test_long_response_is_stored_in_full_and_redacted(self):
        long_reason = "很长" * 400  # > 400 字符
        body = ok_body()
        body["choices"][0]["message"]["content"] = json.dumps(
            {"order": ["SYN-A", "SYN-B", "SYN-C"], "reason": long_reason + TEST_KEY}
        )
        provider, _ = self._provider(MockResponse(body=body))
        response = self._respond(provider)
        detail = response.detail
        stored = detail["raw_response_text"]
        self.assertGreater(len(stored), 400, "完整正文不得被二次截断到 400 字符")
        self.assertNotIn(TEST_KEY, stored, "落盘正文必须脱敏")
        self.assertEqual(detail["candidate_content"], response.raw_text)
        self.assertEqual(detail["usage"]["prompt_tokens"], 120)

    def test_missing_model_in_body_is_null_not_faked(self):
        body = ok_body()
        body.pop("model")
        provider, _ = self._provider(MockResponse(body=body))
        response = self._respond(provider)
        self.assertIsNone(response.served_model, "返回里没有 model 时必须 null，不用请求/配置 model 冒充")
        self.assertIsNone(response.detail["served_model"])

    def test_incomplete_failure_keeps_usage_content_and_model(self):
        body = ok_body(
            finish="length",
            usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
            model="served-len",
        )
        provider, _ = self._provider(MockResponse(body=body))
        with self.assertRaises(formal_module.ProviderSentError) as ctx:
            self._respond(provider)
        error = ctx.exception
        self.assertEqual(error.usage["prompt_tokens"], 50, "已知 usage 必须传播")
        self.assertTrue(error.raw_text, "候选 content 必须保留")
        self.assertEqual(error.detail["served_model"], "served-len")
        self.assertEqual(error.detail["finish_reason"], "length")
        self.assertGreater(len(error.detail["raw_response_text"]), 0)

    def test_incomplete_failure_usage_reaches_batch_record(self):
        body = ok_body(
            finish="length",
            usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        )
        provider, _ = self._provider(MockResponse(body=body))
        batch_dir = self.root / "b"
        batch_dir.mkdir()
        binding = formal_module.binding_by_id()["T01-initial-baseline"]
        formal_module.create_freeze(
            batch_dir,
            batch_id="b",
            prompt_stage=formal_module.CANDIDATE_STAGE,
            request_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            provider_kind=provider.kind,
            bindings=[binding],
        )
        result = formal_module.evaluate_candidates(
            binding=binding,
            provider=provider,
            batch_dir=batch_dir,
            candidate_batch_ref="b:T01-initial-baseline",
            requested_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            frozen_prompt=formal_module.read_step1(batch_dir)["prompt"],
        )
        self.assertEqual(result["attempt_count"], 1)
        entry = formal_module.read_step2(batch_dir)[0]
        self.assertIsNotNone(entry["usage"], "第二步记录不得丢掉已知 usage")
        self.assertEqual(entry["usage"]["prompt_tokens"], 50)
        self.assertEqual(entry["cost"]["cost_basis"], ai_budget.COST_ESTIMATE)
        self.assertTrue(entry["raw_text"], "候选 content 必须写进第二步记录")
        self.assertNotIn(TEST_KEY, json.dumps(entry, ensure_ascii=False))

    def test_timeout_without_body_is_null_with_reason(self):
        provider, _ = self._provider(MockResponse(raise_timeout=True))
        with self.assertRaises(formal_module.ProviderSentError) as ctx:
            self._respond(provider)
        detail = ctx.exception.detail
        self.assertIsNone(detail["raw_response_text"], "没收到正文 → null + 原因")
        self.assertIsNone(detail["usage"])
        self.assertTrue(detail["unknown_reason"] or detail["error_code"])


class GenerationParamTests(RealAdapterCase):
    def test_unsupported_param_blocks_before_send(self):
        provider, transport = self._provider(MockResponse(body=ok_body()))
        with self.assertRaises(formal_module.ProviderBlocked) as ctx:
            self._respond(provider, params={"temperature": 0.2, "max_tokens": 128, "top_p": 0.9})
        self.assertIn(formal_module.DEGRADE_CONFIG_BLOCKED, str(ctx.exception))
        self.assertEqual(transport.calls, [])
        self.assertEqual(provider.calls, 0)
        self.assertEqual(AiLedger.objects.count(), 0)
        self.assertEqual(AiBudget.current().reserved_micros, 0, "阻断不得留下预留")

    def test_zero_or_illegal_max_tokens_is_rejected_not_defaulted(self):
        for bad in (0, -5, 99_999, "abc"):
            with self.subTest(bad=bad):
                provider, transport = self._provider(MockResponse(body=ok_body()))
                with self.assertRaises(formal_module.ProviderBlocked):
                    self._respond(provider, params={"max_tokens": bad})
                self.assertEqual(transport.calls, [], f"max_tokens={bad} 不得静默换默认值")

    def test_supported_params_only_go_into_payload(self):
        provider, transport = self._provider(MockResponse(body=ok_body()))
        self._respond(provider, params={"temperature": 0.7, "max_tokens": 256})
        payload = transport.calls[0]["payload"]
        self.assertEqual(payload["max_tokens"], 256)
        self.assertEqual(payload["temperature"], 0.7)


class PriceTablePathTests(RealAdapterCase):
    def test_config_price_table_is_used_when_price_arg_absent(self):
        """配置里有已核实价表：直接用，不要求另填。"""

        provider = formal_module.RealAdapterProvider(config=test_config(), price=None)
        self.assertIsNotNone(provider.price)
        self.assertTrue(provider.price.configured)
        provider.client.transport = MockTransport([MockResponse(body=ok_body())])
        response = self._respond(provider)
        self.assertEqual(response.detail["price_version"], TEST_PRICE.version)

    def test_database_price_table_is_used_when_config_price_empty(self):
        """配置价表为空但数据库价表有效：按系统原有口径回退到预算价表。"""

        empty_price_config = test_config(price_table=PriceTable())
        provider = formal_module.RealAdapterProvider(config=empty_price_config, price=None)
        self.assertIsNone(provider.price)
        provider.client.transport = MockTransport([MockResponse(body=ok_body())])
        response = self._respond(provider)
        self.assertEqual(response.detail["price_version"], TEST_PRICE.version)
        self.assertGreater(response.detail["reserved_micros"], 0)

    def test_no_price_anywhere_blocks_without_sending(self):
        """两边都没有有效价表 → 未发送阻断，不能在候选评价里误计成已发送失败。"""

        budget = AiBudget.current()
        budget.price_version = ""
        budget.price_source_date = ""
        budget.input_micros_per_million = 0
        budget.cached_input_micros_per_million = 0
        budget.output_micros_per_million = 0
        budget.save()
        provider = formal_module.RealAdapterProvider(
            config=test_config(price_table=PriceTable()), price=None
        )
        transport = MockTransport([MockResponse(body=ok_body())])
        provider.client.transport = transport
        with self.assertRaises(formal_module.ProviderBlocked) as ctx:
            self._respond(provider)
        self.assertIn(formal_module.DEGRADE_CONFIG_BLOCKED, str(ctx.exception))
        self.assertEqual(transport.calls, [])
        self.assertEqual(AiLedger.objects.count(), 0)

    def test_no_price_path_counts_zero_attempts_in_candidate_loop(self):
        budget = AiBudget.current()
        budget.price_version = ""
        budget.price_source_date = ""
        budget.input_micros_per_million = 0
        budget.output_micros_per_million = 0
        budget.save()
        provider = formal_module.RealAdapterProvider(
            config=test_config(price_table=PriceTable()), price=None
        )
        transport = MockTransport([MockResponse(body=ok_body())])
        provider.client.transport = transport
        binding = formal_module.binding_by_id()["T01-initial-baseline"]
        batch_dir = self.root / "noprice"
        batch_dir.mkdir()
        formal_module.create_freeze(
            batch_dir,
            batch_id="noprice",
            prompt_stage=formal_module.CANDIDATE_STAGE,
            request_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            provider_kind=provider.kind,
            bindings=[binding],
        )
        result = formal_module.evaluate_candidates(
            binding=binding,
            provider=provider,
            batch_dir=batch_dir,
            candidate_batch_ref="noprice:T01-initial-baseline",
            requested_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            frozen_prompt=formal_module.read_step1(batch_dir)["prompt"],
        )
        self.assertEqual(result["attempt_count"], 0, "价表缺失属未发送，不能计 provider_error")
        self.assertEqual(result["not_requested_reason"], formal_module.DEGRADE_CONFIG_BLOCKED)
        self.assertEqual(formal_module.read_step2(batch_dir), [])
        self.assertEqual(AiLedger.objects.count(), 0)


class FrozenRequestTests(RealAdapterCase):
    def test_frozen_messages_and_params_go_into_the_request_payload(self):
        provider, transport = self._provider(MockResponse(body=ok_body()))
        self._respond(provider)
        self.assertEqual(len(transport.calls), 1)
        payload = transport.calls[0]["payload"]
        self.assertEqual(payload["messages"], frozen_messages(), "冻结 messages 必须原样进请求体")
        self.assertEqual(payload["model"], "frozen-model-x", "请求 model 由我方请求定义")
        self.assertEqual(payload["max_tokens"], 512, "冻结 max_tokens 必须生效")
        self.assertEqual(payload["temperature"], 0.3, "冻结 temperature 必须生效")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_served_model_recorded_separately_from_requested(self):
        provider, _ = self._provider(MockResponse(body=ok_body(model="deepseek-flash-2026")))
        response = self._respond(provider)
        self.assertEqual(response.requested_model, "frozen-model-x")
        self.assertEqual(response.served_model, "deepseek-flash-2026")
        self.assertEqual(response.detail["served_model"], "deepseek-flash-2026")
        self.assertEqual(response.detail["requested_model"], "frozen-model-x")

    def test_default_chat_entry_still_uses_config_model_and_build_messages(self):
        """原系统 chat 入口行为不变：用配置 model 与 build_messages。"""

        transport = MockTransport([MockResponse(body=ok_body())])
        client = DeepSeekClient(test_config(), transport=transport)
        result = client.chat(stage="candidate", user_text="请给候选", context="ctx")
        self.assertTrue(result.ok)
        payload = transport.calls[0]["payload"]
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertNotIn("temperature", payload, "未显式给 temperature 时不进请求体")
        roles = [item["role"] for item in payload["messages"]]
        self.assertEqual(roles[0], "system")


class BudgetIntegrationTests(RealAdapterCase):
    def test_reserve_then_settle_on_shared_budget(self):
        provider, _ = self._provider(MockResponse(body=ok_body()))
        before = AiBudget.current()
        self._respond(provider)
        after = AiBudget.current()
        # 共享那一份预算：预留已释放、实际占用进 spent（不是另开额度）
        self.assertEqual(after.reserved_micros, 0)
        self.assertGreater(after.spent_micros, before.spent_micros)
        ledger = AiLedger.objects.filter(stage=formal_module.CANDIDATE_STAGE).order_by("-id").first()
        self.assertIsNotNone(ledger)
        self.assertEqual(ledger.price_version, TEST_PRICE.version)

    def test_usage_missing_keeps_conservative_reservation_and_no_zero_filling(self):
        body = ok_body()
        body.pop("usage")
        provider, _ = self._provider(MockResponse(body=body))
        response = self._respond(provider)
        detail = response.detail
        self.assertEqual(detail["cost_basis"], ai_budget.COST_RESERVED, "usage 未知 → 保留保守占用")
        self.assertIsNone(detail["settled_micros"] if detail["cost_basis"] == "estimate" else None)
        self.assertTrue(detail["unknown_reason"])
        self.assertGreater(detail["reserved_micros"], 0)
        # 本地占用进了 spent（保守上界），不是 0
        self.assertGreater(AiBudget.current().spent_micros, 0)

    def test_contradictory_usage_is_treated_as_unknown(self):
        body = ok_body(usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 999})
        provider, _ = self._provider(MockResponse(body=body))
        response = self._respond(provider)
        self.assertFalse(response.usage["known"])
        self.assertEqual(response.detail["cost_basis"], ai_budget.COST_RESERVED)
        self.assertTrue(response.detail["unknown_reason"])

    def test_budget_zero_blocks_before_sending(self):
        budget = AiBudget.current()
        budget.budget_micros = 0
        budget.save()
        provider, transport = self._provider(MockResponse(body=ok_body()))
        with self.assertRaises(formal_module.ProviderBlocked) as ctx:
            self._respond(provider)
        self.assertIn(formal_module.DEGRADE_BUDGET, str(ctx.exception))
        self.assertEqual(transport.calls, [], "预算不足不得发出请求")
        self.assertEqual(provider.calls, 0)
        self.assertEqual(AiLedger.objects.count(), 0, "未发送不得留下账项")

    def test_no_key_blocks_before_sending(self):
        provider, transport = self._provider(
            MockResponse(body=ok_body()), config=test_config(api_key="")
        )
        # MockTransport 会跳过 live_blockers，这里换成真实传输名以验证阻断路径
        provider.client.transport.name = "live"
        with self.assertRaises(formal_module.ProviderBlocked) as ctx:
            self._respond(provider)
        self.assertIn(formal_module.DEGRADE_CONFIG_BLOCKED, str(ctx.exception))
        self.assertEqual(provider.calls, 0)

    def test_oversized_input_blocks_before_sending(self):
        provider, transport = self._provider(
            MockResponse(body=ok_body()), config=test_config(max_input_bytes=64)
        )
        with self.assertRaises(formal_module.ProviderBlocked) as ctx:
            self._respond(provider)
        self.assertIn(formal_module.DEGRADE_CONFIG_BLOCKED, str(ctx.exception))
        self.assertEqual(transport.calls, [])
        self.assertEqual(AiLedger.objects.count(), 0)


class SentFailureTests(RealAdapterCase):
    def test_http_error_counts_one_attempt_and_keeps_raw(self):
        provider, transport = self._provider(
            MockResponse(status_code=500, body={"error": "boom"})
        )
        with self.assertRaises(formal_module.ProviderSentError) as ctx:
            self._respond(provider)
        self.assertEqual(provider.calls, 1, "已发送 → 计一次调用")
        self.assertEqual(len(transport.calls), 1, "无隐式重试")
        detail = ctx.exception.detail
        self.assertEqual(detail["http_status"], 500)
        self.assertTrue(detail["raw_response_text"])

    def test_timeout_counts_one_attempt(self):
        provider, transport = self._provider(MockResponse(raise_timeout=True))
        with self.assertRaises(formal_module.ProviderSentError):
            self._respond(provider)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(transport.calls), 1)

    def test_truncated_finish_reason_is_not_a_complete_candidate(self):
        provider, _ = self._provider(
            MockResponse(body=ok_body(finish="length", usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}))
        )
        with self.assertRaises(formal_module.ProviderSentError) as ctx:
            self._respond(provider)
        detail = ctx.exception.detail
        self.assertEqual(detail["error_code"], "AI_INCOMPLETE")
        self.assertIn("length", json.dumps(detail, ensure_ascii=False))

    def test_incomplete_usage_still_settles_from_known_tokens(self):
        """截断但 usage 已知：按已知 usage 估算本地占用（不是保留满额）。"""

        provider, _ = self._provider(
            MockResponse(
                body=ok_body(
                    finish="length",
                    usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                )
            )
        )
        with self.assertRaises(formal_module.ProviderSentError) as ctx:
            self._respond(provider)
        detail = ctx.exception.detail
        self.assertEqual(detail["cost_basis"], ai_budget.COST_ESTIMATE)
        self.assertLess(detail["settled_micros"], detail["reserved_micros"])


class CandidateLoopTests(RealAdapterCase):
    def _evaluate(self, provider, *, task_id="T01-initial-baseline", params=None):
        binding = formal_module.binding_by_id()[task_id]
        batch_dir = self.root / "b"
        batch_dir.mkdir(exist_ok=True)
        formal_module.create_freeze(
            batch_dir,
            batch_id="b",
            prompt_stage=formal_module.CANDIDATE_STAGE,
            request_model="frozen-model-x",
            generation_params=params or {"temperature": 0.3, "max_tokens": 512},
            provider_kind=provider.kind,
            bindings=[binding],
        )
        return formal_module.evaluate_candidates(
            binding=binding,
            provider=provider,
            batch_dir=batch_dir,
            candidate_batch_ref="b:T01-initial-baseline",
            requested_model="frozen-model-x",
            generation_params=params or {"temperature": 0.3, "max_tokens": 512},
            frozen_prompt=formal_module.read_step1(batch_dir)["prompt"],
        )

    def test_legal_response_is_consumed_and_batch_record_has_no_key(self):
        provider, _ = self._provider(MockResponse(body=ok_body()))
        result = self._evaluate(provider)
        self.assertTrue(result["ai_passed"])
        step2 = formal_module.read_step2(self.root / "b")
        self.assertEqual(len(step2), 1)
        text = json.dumps(step2, ensure_ascii=False)
        self.assertNotIn(TEST_KEY, text, "证据里不得出现 Key")
        self.assertNotIn("Authorization", text)
        entry = step2[0]
        self.assertEqual(entry["provider_detail"]["finish_reason"], "stop")
        self.assertEqual(entry["cost"]["actual_verifiable_micros"], None, "实扣仍是独立字段")
        self.assertGreater(entry["cost"]["local_reservation_micros"], 0)
        self.assertEqual(entry["cost"]["price_version"], TEST_PRICE.version)

    def test_feedback_second_round_sends_frozen_messages_again(self):
        """首份缺必去 → 第 2 次请求仍是冻结 messages，且带上首份回答与错误。"""

        first = ok_body(order=("SYN-A", "SYN-B"))
        second = ok_body(order=("SYN-A", "SYN-C", "SYN-B"))
        provider, transport = self._provider(MockResponse(body=first), MockResponse(body=second))
        result = self._evaluate(provider, task_id="T02-initial-must-visit-c")
        self.assertTrue(result["ai_passed"])
        self.assertEqual(len(transport.calls), 2)
        second_payload = transport.calls[1]["payload"]
        frozen_prompt = formal_module.read_step1(self.root / "b")["prompt"]
        # 第 2 次仍用**冻结的**系统提示与用户模板
        self.assertEqual(second_payload["messages"][0]["content"], frozen_prompt["system_prompt"])
        self.assertEqual(second_payload["messages"][1]["content"], frozen_prompt["user_template"])
        tail = json.dumps(second_payload["messages"], ensure_ascii=False)
        self.assertIn("MUST_VISIT_MISSING", tail)
        self.assertIn("SYN-A", tail)
        self.assertEqual(len(AiLedger.objects.all()), 2, "两次请求两笔账项")

    def test_provider_failure_is_recorded_as_one_attempt_and_ga_can_continue(self):
        provider, _ = self._provider(MockResponse(status_code=500, body={"error": "boom"}))
        result = self._evaluate(provider)
        self.assertFalse(result["ai_passed"])
        self.assertEqual(result["attempt_count"], 1)
        self.assertEqual(result["attempts"][0]["status"], "provider_error")
        self.assertTrue(result["provider_error"])
        # B 组退化原因保留失败来源；A 组不受影响
        binding = formal_module.binding_by_id()["T01-initial-baseline"]
        route, kind, _ = formal_module.injection_route_for(result)
        self.assertIsNone(route)
        self.assertEqual(kind, formal_module.INJECT_NONE)
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=result,
            batch_id="probe",
        )
        self.assertTrue(record["formally_passed"] or record["status"])

    def test_budget_zero_keeps_zero_attempts_and_ga_continues(self):
        budget = AiBudget.current()
        budget.budget_micros = 0
        budget.save()
        provider, transport = self._provider(MockResponse(body=ok_body()))
        result = self._evaluate(provider)
        self.assertEqual(result["attempt_count"], 0)
        self.assertEqual(result["not_requested_reason"], formal_module.DEGRADE_BUDGET)
        self.assertEqual(transport.calls, [])
        self.assertEqual(formal_module.read_step2(self.root / "b"), [], "未发送不得写调用后记录")
        self.assertEqual(AiLedger.objects.count(), 0)


class CandidateReuseTests(RealAdapterCase):
    def test_one_batch_per_task_is_reused_across_seeds_without_extra_charge(self):
        """10 种子复用同一批候选：只发生一次请求、一笔账项。"""

        provider, transport = self._provider(MockResponse(body=ok_body()))
        binding = formal_module.binding_by_id()["T01-initial-baseline"]
        batch_dir = self.root / "reuse"
        batch_dir.mkdir()
        formal_module.create_freeze(
            batch_dir,
            batch_id="reuse",
            prompt_stage=formal_module.CANDIDATE_STAGE,
            request_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            provider_kind=provider.kind,
            bindings=[binding],
        )
        candidates = formal_module.evaluate_candidates(
            binding=binding,
            provider=provider,
            batch_dir=batch_dir,
            candidate_batch_ref="reuse:T01-initial-baseline",
            requested_model="frozen-model-x",
            generation_params={"temperature": 0.3, "max_tokens": 512},
            frozen_prompt=formal_module.read_step1(batch_dir)["prompt"],
        )
        spent_before = AiBudget.current().spent_micros
        for seed in task_defs.SEEDS:
            formal_module.run_one(
                binding=binding,
                group=task_defs.GROUP_FIXTURE,
                seed=seed,
                candidates=candidates,
                batch_id="reuse",
            )
        self.assertEqual(len(transport.calls), 1, "10 个种子不得重复请求")
        self.assertEqual(AiLedger.objects.count(), 1, "10 个种子不得重复计费")
        self.assertEqual(AiBudget.current().spent_micros, spent_before, "复用不得再扣占")


if __name__ == "__main__":
    unittest.main()
