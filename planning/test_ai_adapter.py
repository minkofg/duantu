"""适配器测试：配置约束、脱敏、严格校验、调用分类、无隐式重试与官方接口契约。

核验依据 `docs/实施/T4-官方接口核验.md`：默认 `deepseek-flash`、关闭思考、JSON 输出、
较小 max_tokens、非流式；`finish_reason` 非 stop 不算完整候选；usage 矛盾标未知。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from django.test import SimpleTestCase

from aiadapter import (
    AiConfig,
    AiHttpError,
    AiParseError,
    AiSchemaError,
    AiTimeout,
    ConfigError,
    DeepSeekClient,
    MockResponse,
    MockTransport,
    PriceTable,
    SOURCE_MOCK,
    clear_registered,
    load_config,
    parse_candidate_order,
    parse_chat_body,
    parse_condition_patch,
    parse_content_json,
    parse_suggestion,
    parse_usage,
    redact,
    redact_mapping,
    register_secret,
)

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = {"SYN-A", "SYN-B", "SYN-C", "SYN-O0"}


def config(**overrides) -> AiConfig:
    base = dict(
        price_table=PriceTable(
            version="test-1",
            source_date="2026-10-26",
            input_micros_per_million=1_000_000,
            cached_input_micros_per_million=100_000,
            output_micros_per_million=4_000_000,
        ),
        api_key="sk-test-not-a-real-key",
    )
    base.update(overrides)
    return AiConfig(**base)


def chat_body(content, *, usage=None, model="deepseek-flash", finish_reason="stop") -> dict:
    return {
        "id": "x",
        "model": model,
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}],
        "usage": usage if usage is not None else {"prompt_tokens": 100, "completion_tokens": 50},
    }


class ConfigTests(SimpleTestCase):
    def test_only_official_https_host_is_accepted(self):
        for bad in ("http://api.deepseek.com", "https://evil.example.com", "https://api.deepseek.com.attacker.test"):
            with self.assertRaises(ConfigError):
                AiConfig(base_url=bad)
        self.assertEqual(AiConfig().base_url, "https://api.deepseek.com")

    def test_default_model_is_the_verified_one(self):
        self.assertEqual(AiConfig().model_id, "deepseek-flash")

    def test_illegal_timeouts_and_limits_are_rejected_safely(self):
        for bad in (
            {"connect_timeout": 0},
            {"connect_timeout": -1},
            {"total_timeout": 0},
            {"max_output_tokens": 0},
            {"max_output_tokens": 9999},
            {"max_input_bytes": 0},
        ):
            with self.assertRaises(ConfigError):
                AiConfig(**bad)

    def test_no_key_means_no_network_and_a_clear_reason(self):
        cfg = AiConfig(price_table=PriceTable())
        self.assertFalse(cfg.has_key)
        self.assertFalse(cfg.live_available)
        self.assertTrue(any("Key" in item for item in cfg.live_blockers()))
        self.assertTrue(any("价格表" in item for item in cfg.live_blockers()))

    def test_safe_summary_never_contains_the_key(self):
        summary = json.dumps(config().safe_summary(), ensure_ascii=False)
        self.assertNotIn("sk-test-not-a-real-key", summary)
        self.assertTrue(config().safe_summary()["has_key"])

    def test_price_table_estimates_in_micros_and_rounds_up(self):
        table = PriceTable(
            version="v",
            source_date="2026-10-26",
            input_micros_per_million=1_000_000,
            cached_input_micros_per_million=100_000,
            output_micros_per_million=4_000_000,
        )
        self.assertEqual(table.estimate_micros(prompt_tokens=1000, cached_tokens=200, completion_tokens=500), 2820)
        self.assertFalse(PriceTable().configured)

    def test_load_config_reads_only_our_variables(self):
        before = dict(os.environ)
        try:
            os.environ.pop("DEEPSEEK_API_KEY", None)
            os.environ.pop("DEEPSEEK_MODEL", None)
            self.assertFalse(load_config(root=ROOT).has_key)
            os.environ["DEEPSEEK_MODEL"] = "deepseek-flash"
            self.assertEqual(load_config(root=ROOT).model_id, "deepseek-flash")
        finally:
            os.environ.clear()
            os.environ.update(before)


class RedactTests(SimpleTestCase):
    def tearDown(self):
        clear_registered()

    def test_common_key_shapes_are_removed(self):
        cleaned = redact("Authorization: Bearer sk-abcdef123456 and api_key=topsecret12345")
        self.assertNotIn("sk-abcdef123456", cleaned)
        self.assertNotIn("topsecret12345", cleaned)

    def test_configured_key_without_sk_prefix_is_removed(self):
        register_secret("test-only-review-key")
        cleaned = redact('{"reason": "echo test-only-review-key"}')
        self.assertNotIn("test-only-review-key", cleaned)
        self.assertIn("已脱敏", cleaned)

    def test_long_text_is_truncated(self):
        cleaned = redact("x" * 5000, limit=100)
        self.assertLess(len(cleaned), 200)
        self.assertIn("已截断", cleaned)

    def test_mapping_keeps_structure(self):
        cleaned = redact_mapping({"a": ["sk-abcdef123456"], "b": {"c": 1}})
        self.assertEqual(sorted(cleaned), ["a", "b"])
        self.assertNotIn("sk-abcdef123456", json.dumps(cleaned))


class SchemaTests(SimpleTestCase):
    def test_patch_accepts_whitelisted_fields(self):
        parsed = parse_condition_patch(
            {
                "patch": {"budget_cents": 6000, "depart_sod": 35100, "candidates": ["SYN-A", "SYN-B"]},
                "questions": ["具体日期？"],
                "reply": "好的",
            },
            allowed_ids=ALLOWED,
        )
        self.assertEqual(parsed.patch["budget_cents"], 6000)
        self.assertEqual(parsed.questions, ("具体日期？",))

    def test_patch_rejects_unknown_field(self):
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"magic": 1}}, allowed_ids=ALLOWED)

    def test_patch_rejects_unknown_or_duplicate_ids(self):
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"candidates": ["SYN-Z"]}}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"candidates": ["SYN-A", "SYN-A"]}}, allowed_ids=ALLOWED)

    def test_patch_distinguishes_omit_from_clear_and_keeps_zero(self):
        parsed = parse_condition_patch({"patch": {"candidates": []}}, allowed_ids=ALLOWED)
        self.assertEqual(parsed.patch["candidates"], [])
        self.assertIn("candidates", parsed.cleared)
        omitted = parse_condition_patch({"patch": {"budget_cents": 0}}, allowed_ids=ALLOWED)
        self.assertEqual(omitted.patch["budget_cents"], 0)
        self.assertNotIn("candidates", omitted.patch)
        self.assertEqual(omitted.cleared, ())

    def test_invalid_calendar_date_is_rejected(self):
        for bad in ("2026-02-30", "2026-13-01", "2026-10-32", "2026/10/26"):
            with self.assertRaises(AiSchemaError):
                parse_condition_patch({"patch": {"date": bad}}, allowed_ids=ALLOWED)
        ok = parse_condition_patch({"patch": {"date": "2026-02-28"}}, allowed_ids=ALLOWED)
        self.assertEqual(ok.patch["date"], "2026-02-28")

    def test_patch_validates_ranges_and_ordering(self):
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"depart_sod": 90000}}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"budget_cents": -1}}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"rest_intervals": [[46800, 43200]]}}, allowed_ids=ALLOWED)

    def test_patch_rejects_must_visit_outside_candidates(self):
        with self.assertRaises(AiSchemaError):
            parse_condition_patch({"patch": {"candidates": ["SYN-A"], "must_visit": ["SYN-B"]}}, allowed_ids=ALLOWED)

    def test_candidate_order_rules_and_empty_order_opt_in(self):
        order = parse_candidate_order({"order": ["SYN-A", "SYN-B"], "reason": "顺路"}, allowed_ids=ALLOWED)
        self.assertEqual(order.order, ("SYN-A", "SYN-B"))
        with self.assertRaises(AiSchemaError):
            parse_candidate_order({"order": []}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_candidate_order({"order": ["SYN-A", "SYN-A"]}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_candidate_order({"order": ["SYN-Z"]}, allowed_ids=ALLOWED)
        with self.assertRaises(AiSchemaError):
            parse_candidate_order({"order": ["SYN-A"]}, allowed_ids=ALLOWED, require_must_visit={"SYN-B"})
        # 仅返程的剩余任务允许合法空 order，由核算裁定
        empty = parse_candidate_order({"order": []}, allowed_ids=ALLOWED, allow_empty=True)
        self.assertEqual(empty.order, ())
        with self.assertRaises(AiSchemaError):
            parse_candidate_order({"order": []}, allowed_ids=ALLOWED, allow_empty=True, require_must_visit={"SYN-B"})

    def test_suggestion_is_capped_at_three_with_diagnostic(self):
        parsed = parse_suggestion(
            {"items": [{"order": [code]} for code in ("SYN-A", "SYN-B", "SYN-C", "SYN-O0")]},
            allowed_ids=ALLOWED,
        )
        self.assertEqual(len(parsed.items), 3)
        self.assertTrue(parsed.truncated)
        self.assertEqual(parsed.dropped, 1)

    def test_suggestion_skips_bad_items_and_keeps_good_ones(self):
        parsed = parse_suggestion({"items": [{"order": ["SYN-Z"]}, {"order": ["SYN-A"]}]}, allowed_ids=ALLOWED)
        self.assertEqual(len(parsed.items), 1)
        self.assertEqual(parsed.dropped, 1)


class UsageTests(SimpleTestCase):
    def test_missing_usage_is_unknown(self):
        usage = parse_usage(None)
        self.assertFalse(usage.known)
        self.assertIsNone(usage.completion_tokens)

    def test_negative_usage_is_unknown(self):
        self.assertFalse(parse_usage({"prompt_tokens": 100, "completion_tokens": -50, "total_tokens": 50}).known)

    def test_cache_usage_cannot_exceed_prompt(self):
        self.assertFalse(
            parse_usage(
                {"prompt_tokens": 100, "prompt_cache_hit_tokens": 101, "prompt_cache_miss_tokens": -1,
                 "completion_tokens": 50}
            ).known
        )

    def test_inconsistent_cache_split_is_unknown(self):
        self.assertFalse(
            parse_usage(
                {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 99,
                 "completion_tokens": 50}
            ).known
        )

    def test_total_must_match_prompt_plus_completion(self):
        self.assertFalse(
            parse_usage({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 999}).known
        )

    def test_consistent_usage_is_known(self):
        usage = parse_usage(
            {"prompt_tokens": 100, "prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80,
             "completion_tokens": 50, "total_tokens": 150}
        )
        self.assertTrue(usage.known)
        self.assertEqual(usage.cached_tokens, 20)


class ClientTests(SimpleTestCase):
    def test_no_key_returns_no_key_without_any_http_call(self):
        class Never:
            name = "live"

            def post_json(self, *args, **kwargs):
                raise AssertionError("无 Key 时不应发起网络请求")

        result = DeepSeekClient(AiConfig(price_table=PriceTable()), Never()).chat(stage="clarify", user_text="hi")
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "AI_NO_KEY")

    def test_missing_price_disables_live_calls(self):
        class Never:
            name = "live"

            def post_json(self, *args, **kwargs):
                raise AssertionError("价格未配置时不应发起网络请求")

        result = DeepSeekClient(AiConfig(api_key="k", price_table=PriceTable()), Never()).chat(
            stage="clarify", user_text="hi"
        )
        self.assertEqual(result.error_code, "AI_LIVE_DISABLED")
        self.assertIn("价格表", result.error_message)

    def test_payload_follows_the_verified_official_contract(self):
        transport = MockTransport([MockResponse(body=chat_body('{"order": ["SYN-A"]}'))])
        client = DeepSeekClient(config(), transport)
        self.assertTrue(client.chat(stage="candidate", user_text="规划").ok)
        payload = transport.calls[0]["payload"]
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertLessEqual(payload["max_tokens"], 2048)
        self.assertFalse(payload["stream"])
        self.assertEqual(len(transport.calls), 1, "不允许隐式重试")

    def test_non_stop_finish_reasons_are_not_complete_candidates(self):
        for reason in ("length", "aborted", "content_filter"):
            body = chat_body('{"order": ["SYN-A"]}', finish_reason=reason)
            result = DeepSeekClient(config(), MockTransport([MockResponse(body=body)])).chat(
                stage="candidate", user_text="规划"
            )
            self.assertFalse(result.ok, f"finish_reason={reason} 被当作完整成功响应")
            self.assertEqual(result.error_code, "AI_INCOMPLETE")
            self.assertIsNotNone(result.raw, "非正常结束也要保留原响应")

    def test_oversized_input_is_rejected_without_sending(self):
        transport = MockTransport([MockResponse(body=chat_body('{"patch": {}}'))])
        client = DeepSeekClient(config(max_input_bytes=200), transport)
        result = client.chat(stage="clarify", user_text="很长" * 500)
        self.assertEqual(result.error_code, "AI_INPUT_TOO_LARGE")
        self.assertEqual(transport.calls, [], "超界输入不得发送")

    def test_serialized_json_escaping_over_24000_bytes_is_rejected_before_sending(self):
        transport = MockTransport([MockResponse(body=chat_body('{"patch": {}}'))])
        client = DeepSeekClient(config(), transport)
        # Raw UTF-8 is ~22,000 bytes, but JSON escaping doubles each quote/backslash/newline past 24,000 bytes.
        escaped_heavy = ('"\\\n' * 7400)
        result = client.chat_messages(messages=[{"role": "user", "content": escaped_heavy}])
        self.assertEqual(result.error_code, "AI_INPUT_TOO_LARGE")
        self.assertEqual(transport.calls, [])

    def test_http_error_and_timeout_are_classified(self):
        result = DeepSeekClient(config(), MockTransport([MockResponse(status_code=500, raw_text="boom")])).chat(
            stage="clarify", user_text="hi"
        )
        self.assertEqual(result.error_code, "AI_HTTP_ERROR")
        self.assertEqual(
            DeepSeekClient(config(), MockTransport([MockResponse(raise_timeout=True)])).chat(
                stage="clarify", user_text="hi"
            ).error_code,
            "AI_TIMEOUT",
        )
        self.assertEqual(
            DeepSeekClient(config(), MockTransport([MockResponse(raise_http=True)])).chat(
                stage="clarify", user_text="hi"
            ).error_code,
            "AI_HTTP_ERROR",
        )

    def test_usage_is_recorded_and_unknown_stays_none(self):
        transport = MockTransport([MockResponse(body=chat_body('{"patch": {}}', usage={}))])
        result = DeepSeekClient(config(), transport).chat(stage="clarify", user_text="hi")
        self.assertTrue(result.ok)
        self.assertFalse(result.chat.usage.known)
        self.assertIsNone(result.chat.usage.prompt_tokens)

    def test_parse_and_structure_errors_are_separated(self):
        _, error = parse_chat_body("not json")
        self.assertIsInstance(error, AiParseError)
        _, error = parse_chat_body(json.dumps({"choices": []}))
        self.assertIsInstance(error, AiParseError)
        _, error = parse_chat_body(json.dumps({"choices": [{"message": {}}]}))
        self.assertIsInstance(error, AiParseError)

    def test_content_json_accepts_fenced_output(self):
        parsed, error = parse_content_json('```json\n{"order": ["SYN-A"]}\n```')
        self.assertIsNone(error)
        self.assertEqual(parsed["order"], ["SYN-A"])
        _, error = parse_content_json("不是 JSON")
        self.assertIsInstance(error, AiParseError)

    def test_raw_body_is_preserved_even_when_parsing_fails(self):
        result = DeepSeekClient(config(), MockTransport([MockResponse(raw_text="REVIEW-RAW-INVALID-JSON")])).chat(
            stage="candidate", user_text="规划"
        )
        self.assertFalse(result.ok)
        self.assertIsNotNone(result.raw)
        self.assertIn("REVIEW-RAW-INVALID-JSON", result.raw.body_text)

    def test_response_body_is_truncated_by_byte_limit(self):
        big = "x" * 5000
        transport = MockTransport([MockResponse(body=chat_body(json.dumps({"reply": big})))])
        raw = transport.post_json("https://api.deepseek.com", {}, {"a": 1}, timeout=1.0, max_bytes=256)
        self.assertTrue(raw.truncated)
        self.assertLessEqual(len(raw.body_text.encode("utf-8")), 256)

        result = DeepSeekClient(config(max_response_bytes=256), MockTransport([MockResponse(body=chat_body(json.dumps({"reply": big})))])).chat(
            stage="clarify", user_text="hi"
        )
        self.assertFalse(result.ok)
        self.assertTrue(result.raw.truncated)

    def test_authorization_header_never_appears_in_results(self):
        transport = MockTransport([MockResponse(body=chat_body('{"patch": {}}'))])
        client = DeepSeekClient(config(), transport)
        result = client.chat(stage="clarify", user_text="hi")
        self.assertTrue(result.ok)
        blob = json.dumps(
            {"summary": client.safe_summary(), "request": result.chat.raw.request_excerpt, "content": result.chat.content},
            ensure_ascii=False,
        )
        self.assertNotIn("sk-test-not-a-real-key", blob)
        self.assertNotIn("sk-test-not-a-real-key", redact(json.dumps(transport.calls[0]["headers"])))
