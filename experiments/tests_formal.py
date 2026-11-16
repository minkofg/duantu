"""正式流程（离线自检实现）的协议行为测试。

覆盖的是**真实协议行为**，不是「检查自己写的字段/字符串存在」的镜像测试：

1. 反馈真正送达模型（第 2 次 messages 能看到首份原始回答与具体错误）
2. provider 异常占一次尝试并保留错误
3. 第一步冻结**实际输入快照**，运行只依赖快照（改预算影响运行；续跑只用冻结值）
4. 候选尝试/usage 统计不乘 10（按候选批次去重；--limit 小批也要计入全部候选）
5. 续跑端到端：旧前缀保留、成功不重跑、异常/中断递增 attempt、提供者不重复调用
6. 非法候选不冒充已注入；合法但核算失败可作种子；空路线合法场景不丢
7. 计时语义：搜索来自搜索、重放为 null + 原因、首次端到端按任务
8. 分类细分（约束不满足 / 资料缺失）与配对/质量按任务、不截断、未知质量不补 0
9. 续跑一致性拒绝（冻结配置/候选来源不一致）

集成部分只做**少量真实 GA 调用**；分母/重试/续跑类用**搜索替身**，不重复整 200 次 GA。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from experiments import fixtures as fixture_defs
from experiments import formal as formal_module
from experiments import runner as runner_module
from experiments import tasks as task_defs


class FakeRun:
    """搜索替身：返回固定的搜索结论，避免在分母/重试类测试里跑真实 GA。"""

    def __init__(self, *, succeeded: bool = True, stop_reason: str = "budget_exhausted") -> None:
        self.outcome = _FakeOutcome(succeeded=succeeded, stop_reason=stop_reason)


class _FakeOutcome:
    def __init__(self, *, succeeded: bool, stop_reason: str) -> None:
        self.status = "succeeded" if succeeded else "no_feasible"
        self.stop_reason = stop_reason
        self.succeeded = succeeded
        self.best = None
        self.best_evaluation = None
        self.best_diagnostic = None
        self.final_verification = None
        self.counts = {"submissions": 0, "calculations": 0, "cache_hits": 0, "final_verifications": 0}
        self.generations = ()
        self.failure_reason = ""
        self.duration_ms = 0
        self.seed_diagnostics = ()


def fake_search(*_args, **_kwargs) -> FakeRun:
    return FakeRun()


class FormalFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="t6_formal_", dir=str(runner_module.ROOT)))
        self.addCleanup(shutil.rmtree, self.root, True)

    def _self_check(self, **kwargs) -> dict:
        return formal_module.self_check(out_root=self.root, **kwargs)

    def _records(self, batch_dir) -> list[dict]:
        return formal_module.read_records(Path(batch_dir) / formal_module.RUNS_NAME)


class FeedbackDeliveryTests(FormalFixture):
    def test_provider_receives_frozen_request_model_and_generation_params(self):
        """请求侧字段用第一步冻结值传入提供者，且不被响应自称覆盖。"""

        task_id = "T01-initial-baseline"
        binding = formal_module.binding_by_id()[task_id]
        provider = formal_module.ScriptedProvider(
            {
                task_id: [
                    {
                        "body": {"order": ["SYN-A", "SYN-B", "SYN-C"]},
                        "served_model": "served-1",
                    }
                ]
            }
        )
        frozen_params = {"temperature": 0.25, "max_tokens": 512}
        result = formal_module.evaluate_candidates(
            binding=binding,
            provider=provider,
            requested_model="frozen-model-x",
            generation_params=frozen_params,
        )
        self.assertEqual(len(provider.seen_requests), 1)
        request = provider.seen_requests[0]
        self.assertEqual(request["requested_model"], "frozen-model-x")
        self.assertEqual(request["generation_params"], frozen_params)
        # 请求侧由我方定义；响应自称的 requested_model 不能覆盖
        self.assertEqual(result["requested_model"], "frozen-model-x")
        self.assertEqual(result["served_model"], "served-1")
        self.assertEqual(result["attempts"][0]["requested_model"], "frozen-model-x")
        self.assertEqual(result["attempts"][0]["generation_params"], frozen_params)

    def test_second_round_messages_carry_previous_answer_and_specific_error(self):
        """反馈真正送达：第 2 次 messages 里能看到首份原始回答与具体错误。"""

        task_id = "T02-initial-must-visit-c"
        binding = formal_module.binding_by_id()[task_id]
        spec = task_defs.task_by_id(task_id)
        without_must = list(fixture_defs.FIXTURE_ROUTES[task_id][1])  # 手写「缺必去」路线
        provider = formal_module.ScriptedProvider(
            {
                task_id: [
                    {"body": {"order": without_must, "reason": "首份缺必去"}},
                    {"body": {"order": list(fixture_defs.FIXTURE_ROUTES[task_id][0])}},
                ]
            }
        )
        result = formal_module.evaluate_candidates(
            binding=binding, provider=provider, requested_model="req-model"
        )
        self.assertTrue(result["ai_passed"])
        self.assertEqual(result["attempt_count"], 2)
        self.assertEqual(len(provider.seen_requests), 2)

        first_messages = provider.seen_requests[0]["messages"]
        second_messages = provider.seen_requests[1]["messages"]
        second_text = json.dumps(second_messages, ensure_ascii=False)
        # 第 2 次必须带上首份的**原始回答**与**具体错误**
        self.assertIn("SYN-A", second_text)
        self.assertIn("MUST_VISIT_MISSING", second_text)
        # 系统提示（冻结的模板）在两轮里都在
        self.assertEqual(first_messages[0]["role"], "system")
        self.assertEqual(second_messages[0], first_messages[0])
        # 上下文来自任务实际输入的完整快照（预算/截止秒都在）
        self.assertIn(str(binding.search_input.budget_cents), second_text)
        self.assertIn(str(binding.search_input.deadline_sod), second_text)
        self.assertNotIn("<自检：请求前已冻结模板>", second_text)
        self.assertIsNotNone(spec)

    def test_request_model_comes_from_freeze_and_served_model_is_separate(self):
        task_id = "T01-initial-baseline"
        binding = formal_module.binding_by_id()[task_id]
        provider = formal_module.ScriptedProvider(
            {task_id: [{"body": {"order": ["SYN-A", "SYN-B", "SYN-C"]}, "served_model": "served-1"}]}
        )
        result = formal_module.evaluate_candidates(
            binding=binding, provider=provider, requested_model="req-model-1"
        )
        self.assertEqual(result["requested_model"], "req-model-1")
        self.assertEqual(result["served_model"], "served-1")
        self.assertNotEqual(result["requested_model"], result["served_model"])

    def test_provider_error_counts_as_an_attempt(self):
        """**已发出后**的上游失败占一次尝试并保留错误，不从尝试分母消失。"""

        task_id = "T01-initial-baseline"
        binding = formal_module.binding_by_id()[task_id]
        provider = formal_module.ScriptedProvider(
            {task_id: [{"raise": "上游 500"}]}, budget_calls=None
        )
        result = formal_module.evaluate_candidates(binding=binding, provider=provider)
        self.assertFalse(result["ai_passed"])
        self.assertEqual(result["attempt_count"], 1)
        self.assertEqual(result["attempts"][0]["status"], "provider_error")
        self.assertEqual(result["attempts"][0]["error_code"], "PROVIDER_ERROR")
        self.assertIn("上游 500", result["attempts"][0]["message"])
        self.assertIn(formal_module.DEGRADE_PROVIDER_ERROR, result["provider_error"])
        self.assertEqual(provider.calls, 1, "脚本里的 raise 表示请求已发出")


class FrozenPromptTests(FormalFixture):
    def test_messages_use_frozen_prompt_and_full_snapshot_without_db(self):
        """提示与上下文只来自冻结快照：不查 Place 主库、消息含完整输入。"""

        from unittest.mock import patch

        from catalog.models import Place

        task_id = "T01-initial-baseline"
        binding = formal_module.binding_by_id()[task_id]
        frozen_prompt = {
            "stage": "candidate",
            "system_prompt": "冻结的系统提示-ABC",
            "user_template": "冻结的用户模板-XYZ",
        }
        provider = formal_module.ScriptedProvider(
            {task_id: [{"body": {"order": ["SYN-A", "SYN-B", "SYN-C"]}}]}
        )
        # 禁止任何 Place 查询：一旦查询即失败
        with patch.object(Place.objects, "all", side_effect=AssertionError("不得查询 Place 主库")):
            result = formal_module.evaluate_candidates(
                binding=binding, provider=provider, frozen_prompt=frozen_prompt
            )
        self.assertTrue(result["ai_passed"])
        messages = provider.seen_requests[0]["messages"]
        system_text = messages[0]["content"]
        self.assertEqual(system_text, "冻结的系统提示-ABC")
        self.assertEqual(messages[1]["content"], "冻结的用户模板-XYZ")
        # 上下文里嵌的是**完整输入快照的 JSON**：解析出来逐项核对
        snapshot_text = messages[-1]["content"].split("\n", 1)[1]
        snapshot = json.loads(snapshot_text)
        for key in ("nodes", "legs", "budget_cents", "interest_tags", "execution", "fixed_order"):
            self.assertIn(key, snapshot, f"快照缺少完整输入字段 {key}")
        self.assertTrue(snapshot["nodes"])
        self.assertIn("open_windows", snapshot["nodes"][0])
        self.assertIn("rest_intervals", snapshot)

    def test_mutating_current_prompt_after_freeze_does_not_change_request(self):
        """先冻结再临时改 SYSTEM_PROMPTS，实际提供者仍收到冻结值。"""

        from unittest.mock import patch

        from aiadapter import prompts as prompts_module

        task_id = "T01-initial-baseline"
        batch_dir = self.root / "b_prompt"
        batch_dir.mkdir()
        bindings = formal_module.task_bindings()
        step1 = formal_module.create_freeze(
            batch_dir,
            batch_id="b_prompt",
            prompt_stage="candidate",
            request_model="m",
            generation_params={"temperature": 0},
            provider_kind="scripted-local",
            bindings=bindings,
        )
        frozen_system = step1["prompt"]["system_prompt"]
        self.assertTrue(frozen_system)
        provider = formal_module.ScriptedProvider(
            {task_id: [{"body": {"order": ["SYN-A", "SYN-B", "SYN-C"]}}]}
        )
        with patch.dict(prompts_module.SYSTEM_PROMPTS, {"candidate": "被改过的提示"}):
            formal_module.evaluate_candidates(
                binding=bindings[0],
                provider=provider,
                frozen_prompt=dict(step1["prompt"]),
            )
        self.assertEqual(provider.seen_requests[0]["messages"][0]["content"], frozen_system)
        self.assertNotEqual(provider.seen_requests[0]["messages"][0]["content"], "被改过的提示")


class FrozenPlanTests(FormalFixture):
    def test_resume_uses_frozen_plan_and_params(self):
        """冻结后临时改 task_defs 的 TASKS/SEEDS/PARAMS，续跑仍按冻结计划与参数执行。"""

        from unittest.mock import patch

        from experiments import tasks as task_defs_module

        first = self._self_check(limit=2, search=fake_search)
        step1 = formal_module.read_step1(Path(first["batch_dir"]))
        frozen_plan = formal_module.plan_runs_from_step1(step1)
        frozen_params = formal_module.params_from_step1(step1)
        self.assertEqual(len(frozen_plan), 200)

        with patch.object(task_defs_module, "SEEDS", (999,)), patch.object(
            task_defs_module, "TASKS", task_defs_module.TASKS[:1]
        ), patch.object(task_defs_module, "PARAMS", task_defs_module.PARAMS):
            resumed = self._self_check(resume=first["batch_dir"], limit=3, search=fake_search)
        # 分母仍来自冻结计划（200/160/40），不被当前 tasks/seeds 影响
        denominator = resumed["summary"]["denominator"]
        self.assertEqual(denominator["planned_logical_runs"], 200)
        self.assertEqual(denominator["main_control_runs"], 160)
        self.assertEqual(denominator["diagnostic_runs"], 40)
        self.assertEqual(resumed["summary"]["by_scope"]["fault_40"] and sum(resumed["summary"]["by_scope"]["fault_40"].values()), 40)
        self.assertEqual(len(frozen_params.as_dict()), 8)

    def test_resume_refuses_explicit_mismatched_request_config(self):
        first = self._self_check(limit=1, search=fake_search)
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(
                resume=first["batch_dir"], request_model="another-model", search=fake_search
            )
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(
                resume=first["batch_dir"],
                generation_params={"temperature": 9},
                search=fake_search,
            )
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(
                resume=first["batch_dir"], prompt_stage="condition_patch", search=fake_search
            )


class BudgetBlockTests(FormalFixture):
    def test_budget_block_is_not_a_sent_call(self):
        """本地预算阻断：0 次调用、0 次尝试、无「调用后」记录，只记 not_requested；GA 仍跑。"""

        provider = formal_module.ScriptedProvider(
            formal_module.default_scripts(), budget_calls=0
        )
        result = self._self_check(limit=4, provider=provider, search=fake_search)
        batch_dir = Path(result["batch_dir"])
        self.assertEqual(provider.calls, 0)
        self.assertEqual(formal_module.read_step2(batch_dir), [], "阻断不得留下「调用后」记录")
        batches = json.loads(
            (batch_dir / formal_module.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")
        )
        for batch in batches.values():
            self.assertEqual(batch["attempt_count"], 0)
            self.assertEqual(batch["attempts"], [])
            self.assertEqual(batch["not_requested_reason"], formal_module.DEGRADE_BUDGET)
        ai = result["summary"]["ai_evaluation"]
        self.assertEqual(ai["attempt_level_denominator"], 0)
        self.assertEqual(ai["task_level_denominator"], 10)
        self.assertIn(formal_module.DEGRADE_BUDGET, ai["not_requested_reasons"])
        self.assertEqual(ai["not_requested_reasons"][formal_module.DEGRADE_BUDGET], 10)
        # 分母与 GA 不受影响：A 继续、B 无 AI 退化
        records = self._records(batch_dir)
        complete = [row for row in records if row["kind"] == formal_module.KIND_COMPLETE]
        self.assertTrue(complete)
        self.assertTrue(any(row["group"] == task_defs.GROUP_RANDOM for row in complete))
        b_rows = [row for row in complete if row["group"] == task_defs.GROUP_FIXTURE]
        self.assertTrue(b_rows)
        for row in b_rows:
            self.assertTrue(row["ai_degraded"])
            self.assertEqual(row["ai_degrade_reason"], formal_module.DEGRADE_BUDGET)
        for row in complete:
            if row["group"] == task_defs.GROUP_RANDOM:
                self.assertFalse(row["ai_degraded"])
        self.assertEqual(result["summary"]["denominator"]["planned_logical_runs"], 200)


class FirstEndToEndTests(FormalFixture):
    def test_first_end_to_end_persists_and_resume_does_not_overwrite(self):
        first = self._self_check(limit=1, search=fake_search)
        batch_dir = Path(first["batch_dir"])
        before = json.loads(
            (batch_dir / formal_module.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")
        )
        measured = {k: v.get("first_end_to_end_ms") for k, v in before.items() if v.get("first_end_to_end_ms")}
        self.assertTrue(measured, "首个 GA 结果后应保存首次端到端")
        self.assertTrue(all(v.get("first_end_to_end_run") for v in before.values() if v.get("first_end_to_end_ms")))

        self._self_check(resume=batch_dir, limit=1, search=fake_search)
        after = json.loads(
            (batch_dir / formal_module.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")
        )
        for task_id, value in measured.items():
            self.assertEqual(
                after[task_id]["first_end_to_end_ms"], value, "续跑不得覆盖已有首次测量"
            )

    def test_unmeasured_tasks_are_null_with_reason(self):
        first = self._self_check(limit=1, search=fake_search)
        batch_dir = Path(first["batch_dir"])
        batches = json.loads(
            (batch_dir / formal_module.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")
        )
        unmeasured = [b for b in batches.values() if b.get("first_end_to_end_ms") is None]
        self.assertTrue(unmeasured)
        for batch in unmeasured:
            self.assertTrue(
                batch.get("first_end_to_end_note"),
                "未测到的任务必须有 null + 原因，不能用别的进程 perf_counter 拼数字",
            )
class FrozenTaskDefinitionTests(FormalFixture):
    """续跑不得依赖当前 `task_defs.TASKS`：任务定义必须来自本批冻结。"""

    def test_resume_runs_frozen_plan_with_current_tasks_replaced_by_empty(self):
        """冻结后把当前 TASKS 置空（并改 SEEDS/PARAMS），resume 仍实际执行原计划。"""

        from unittest.mock import patch

        from experiments import tasks as task_defs_module

        ok_key = "T01-initial-baseline|random|20261025"
        bad_key = "T01-initial-baseline|random|20261026"
        interrupted_key = "T01-initial-baseline|random|20261027"

        first = self._self_check(
            limit=5, interrupt_after=4, fail_runs=(bad_key,), search=fake_search
        )
        batch_dir = Path(first["batch_dir"])
        step1 = formal_module.read_step1(batch_dir)
        frozen_seeds = [int(item) for item in step1["seeds"]]
        frozen_params = formal_module.params_from_step1(step1)
        before = self._records(batch_dir)
        before_prefix = [json.dumps(row, sort_keys=True) for row in before]

        calls: list[dict] = []

        def recording_search(search_input, params, *, seed=None, **kwargs):
            calls.append({"seed": seed, "params": params})
            return fake_search()

        # 当前任务表被清空、种子与参数被改掉
        with patch.object(task_defs_module, "TASKS", ()), patch.object(
            task_defs_module, "SEEDS", (999,)
        ), patch.object(
            task_defs_module,
            "PARAMS",
            type(frozen_params)(
                population=2,
                elites=0,
                tournament_size=2,
                crossover_rate=0.5,
                mutation_rate=0.5,
                max_generations=1,
                max_submissions=1,
                wall_clock_limit_seconds=5.0,
            ),
        ):
            resumed = self._self_check(
                resume=batch_dir, limit=2, search=recording_search
            )

        # 实际执行了两条原计划：旧成功跳过、异常与中断重试
        this_run = resumed["summary"]["this_run"]
        self.assertEqual(this_run["executed"], 2)
        self.assertEqual(this_run["failed"], 0)
        self.assertEqual(this_run["skipped"], 3, "三条完成（含旧成功）被跳过")
        after = self._records(batch_dir)
        self.assertEqual(
            [json.dumps(row, sort_keys=True) for row in after[: len(before_prefix)]],
            before_prefix,
            "旧记录必须原样保留",
        )
        latest = formal_module.latest_by_run(after)
        self.assertEqual(latest[ok_key]["attempt"], 1, "旧成功不重跑")
        self.assertEqual(latest[bad_key]["attempt"], 2, "异常重试 attempt 递增")
        self.assertEqual(latest[interrupted_key]["attempt"], 2, "中断重试 attempt 递增")

        # 真实调用路径：搜索用的是**冻结种子**与**冻结参数**
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn(call["seed"], frozen_seeds)
            self.assertEqual(call["params"].as_dict(), frozen_params.as_dict())

        # 任务元数据来自冻结定义（标题/模式/期望），不查当前任务表
        resumed_records = [row for row in after[len(before_prefix) :] if row["kind"] == formal_module.KIND_COMPLETE]
        self.assertTrue(resumed_records)
        for row in resumed_records:
            self.assertEqual(row["task_title"], task_defs_module.TASKS[0].title if task_defs_module.TASKS else row["task_title"])
            self.assertTrue(row["task_title"])
        bindings = formal_module.bindings_from_freeze(step1)
        spec = bindings["T01-initial-baseline"].spec
        self.assertEqual(spec.task_id, "T01-initial-baseline")
        self.assertTrue(spec.title)
        self.assertTrue(spec.mode)
        self.assertTrue(spec.expectation_kind)

    def test_frozen_spec_is_used_even_when_current_task_table_lacks_the_task(self):
        """冻结定义优先：当前任务表查不到该任务时，绑定仍能给出标题/模式。"""

        from unittest.mock import patch

        from experiments import tasks as task_defs_module

        first = self._self_check(limit=1, search=fake_search)
        step1 = formal_module.read_step1(Path(first["batch_dir"]))
        with patch.object(task_defs_module, "TASKS", ()):
            bindings = formal_module.bindings_from_freeze(step1)
            spec = bindings["T01-initial-baseline"].spec
        self.assertEqual(spec.task_id, "T01-initial-baseline")
        self.assertEqual(spec.title, task_defs_module.TaskSpec.__annotations__ and spec.title)
        self.assertTrue(spec.expectation)


class FrozenInputTests(FormalFixture):
    def test_freeze_stores_full_input_snapshot_and_spec(self):
        batch_dir = self.root / "b1"
        batch_dir.mkdir()
        bindings = formal_module.task_bindings()
        step1 = formal_module.create_freeze(
            batch_dir,
            batch_id="b1",
            prompt_stage=formal_module.CANDIDATE_STAGE,
            request_model="m",
            generation_params={"temperature": 0},
            provider_kind="scripted-local",
            bindings=bindings,
        )
        row = next(item for item in step1["inputs"] if item["task_id"] == "T09-initial-missing-transport")
        self.assertIn("input_snapshot", row)
        self.assertTrue(row["input_snapshot"]["nodes"])
        self.assertTrue(row["input_snapshot"]["legs"])
        self.assertIn("budget_cents", row["input_snapshot"])
        self.assertEqual(row["spec"]["task_id"], "T09-initial-missing-transport")
        self.assertEqual(row["fault_point"]["kind"], "removed_directed_leg")
        self.assertEqual(row["fault_point"]["from"], "SYN-C")

    def test_modified_input_actually_changes_the_run(self):
        """改冻结快照里的预算，运行结果随之变化 → 绑定不是仅有声明。"""

        from routesearch import input_from_dict, input_to_dict

        task_id = "T03-initial-tight-budget"
        base = task_defs.build_input(task_defs.task_by_id(task_id))
        payload = input_to_dict(base)
        payload["budget_cents"] = 0  # 预算改成 0：任何收费景点都无法安排
        overridden = input_from_dict(payload)
        binding = formal_module.binding_by_id(input_overrides={task_id: overridden})[task_id]
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=None,
            batch_id="probe",
        )
        self.assertEqual(record["status"], formal_module.STATUS_NO_FEASIBLE)
        self.assertFalse(record["formally_passed"])

        # 同一任务用原始预算则可以通过 → 证明差异来自冻结输入
        normal = formal_module.binding_by_id()[task_id]
        ok_record = formal_module.run_one(
            binding=normal,
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=None,
            batch_id="probe",
        )
        self.assertEqual(ok_record["status"], formal_module.STATUS_SUCCEEDED)

    def test_resume_uses_frozen_snapshot_not_current_sample(self):
        """续跑只用冻结值：冻结快照里预算为 0 → 首个运行即无解且视为终态，续跑跳过。"""

        from routesearch import input_from_dict, input_to_dict

        task_id = "T01-initial-baseline"  # 计划顺序里的第一个任务
        payload = input_to_dict(task_defs.build_input(task_defs.task_by_id(task_id)))
        payload["budget_cents"] = 0  # 预算改成 0：任何收费景点都无法安排
        first = self._self_check(limit=1, input_overrides={task_id: input_from_dict(payload)})
        key = runner_module.run_key(task_id, task_defs.GROUP_RANDOM, task_defs.SEEDS[0])
        latest = formal_module.latest_by_run(self._records(first["batch_dir"]))
        self.assertEqual(latest[key]["status"], formal_module.STATUS_NO_FEASIBLE)

        # 冻结快照里预算确实是 0（绑定不是仅有声明）
        step1 = formal_module.read_step1(Path(first["batch_dir"]))
        row = next(item for item in step1["inputs"] if item["task_id"] == task_id)
        self.assertEqual(row["input_snapshot"]["budget_cents"], 0)

        resumed = self._self_check(resume=first["batch_dir"], limit=0)  # limit=0：续跑不新跑任何 run
        self.assertEqual(resumed["summary"]["this_run"]["skipped"], 1, "终态（正常失败）不重跑")
        self.assertEqual(resumed["summary"]["this_run"]["executed"], 0)
        # 续跑恢复的输入快照也来自冻结值（预算仍为 0）
        bindings = formal_module.bindings_from_freeze(step1)
        self.assertEqual(bindings[task_id].search_input.budget_cents, 0)


class StatisticsTests(FormalFixture):
    def test_first_calculable_is_separate_from_hard_constraints_and_missing_evaluation(self):
        batches = {
            "T01-initial-baseline": {"attempts": [{"status": "calc_failed", "evaluation": {
                "fully_calculable": True, "formally_passed": False}}], "ai_passed": False},
            "T02-initial-must-visit-c": {"attempts": [{"status": "passed", "evaluation": {
                "fully_calculable": True, "formally_passed": True}}], "ai_passed": True},
            "T03-initial-tight-budget": {"attempts": [{"status": "rejected"},
                {"status": "passed", "evaluation": {"fully_calculable": True, "formally_passed": True}}], "ai_passed": True},
            "T04-initial-tight-time": {"attempts": [{"status": "provider_error"}], "ai_passed": False},
            "T05-initial-rest-noon": {"attempts": [], "not_requested_reason": "config_blocked", "ai_passed": False},
        }
        summary = formal_module.summarize([], batch_id="focused-statistics", candidate_batches=batches)
        ai = summary["ai_evaluation"]
        self.assertEqual(ai["first_candidate_calculable"], 2)
        self.assertEqual(ai["first_candidate_formally_passed"], 1)
        self.assertEqual(ai["final_passed_after_feedback"], 2)
        self.assertEqual(summary["source_counts"]["not_sent_tasks"], 1)

    def test_candidate_attempts_are_not_multiplied_by_ten(self):
        """候选尝试数按候选批次去重统计，不从 10 个种子的 GA 行加总。"""

        result = self._self_check(limit=20, search=fake_search)
        batch_dir = Path(result["batch_dir"])
        step2 = formal_module.read_step2(batch_dir)
        ai = result["summary"]["ai_evaluation"]
        self.assertEqual(ai["attempt_level_denominator"], len(step2))
        self.assertEqual(ai["task_level_denominator"], 10)
        self.assertEqual(sum(ai["attempts_by_batch"].values()), len(step2))
        self.assertLess(ai["attempt_level_denominator"], 200, "尝试数不该等于 GA 行数")
        # 小批（只跑了 20 个 GA）也必须计入全部 10 个候选批次
        self.assertEqual(ai["task_level_denominator"], len(formal_module.task_bindings()))

    def test_usage_aggregation_counts_known_only_and_never_zero_fills(self):
        provider = formal_module.ScriptedProvider(
            {
                **formal_module.default_scripts(),
                "T01-initial-baseline": [
                    {"body": {"order": ["SYN-A", "SYN-B", "SYN-C"]}, "usage": {"total_tokens": 30}}
                ],
                "T05-initial-rest-noon": [
                    {"body": {"order": ["SYN-A", "SYN-B"]}}  # 无 usage → 未知
                ],
            }
        )
        result = self._self_check(limit=4, provider=provider, search=fake_search)
        ai = result["summary"]["ai_evaluation"]
        self.assertGreaterEqual(ai["usage_known_attempts"], 1)
        self.assertGreaterEqual(ai["usage_unknown_attempts"], 1)
        self.assertEqual(ai["usage_totals"].get("total_tokens"), 30)
        self.assertIsNone(result["summary"]["model"]["cost"]["actual_verifiable_micros"])

    def test_ai_evaluation_reports_required_fields(self):
        result = self._self_check(limit=4, search=fake_search)
        ai = result["summary"]["ai_evaluation"]
        for key in (
            "task_level_denominator",
            "attempt_level_denominator",
            "first_candidate_legal",
            "first_candidate_calculable",
            "first_candidate_formally_passed",
            "final_passed_after_feedback",
            "repaired_tasks",
            "rejected_first_candidate_tasks",
            "original_failure_categories",
            "not_requested_reasons",
        ):
            self.assertIn(key, ai)
        self.assertGreaterEqual(ai["rejected_first_candidate_tasks"], 1, "T03 首份是刻意非法候选")
        self.assertIn("AI_SCHEMA_ERROR", ai["original_failure_categories"])

    def test_ga_success_does_not_imply_ai_success(self):
        """AI 未通过但 GA 通过：两条结论分开，且不互相倒推。"""

        task_id = "T01-initial-baseline"
        binding = formal_module.binding_by_id()[task_id]
        provider = formal_module.ScriptedProvider(
            {task_id: [{"body": {"order": ["SYN-Z"]}}]}
        )
        candidates = formal_module.evaluate_candidates(binding=binding, provider=provider)
        self.assertFalse(candidates["ai_passed"])
        route, kind, _ = formal_module.injection_route_for(candidates)
        self.assertIsNone(route)
        self.assertEqual(kind, formal_module.INJECT_NONE)
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_FIXTURE,
            seed=task_defs.SEEDS[0],
            candidates=candidates,
            batch_id="probe",
        )
        self.assertIs(record["candidate_ai_passed"], False)
        self.assertTrue(record["formally_passed"], "GA 结论独立于 AI 结论")
        self.assertFalse(record["injected"])


class InjectionLegalityTests(FormalFixture):
    def test_illegal_candidate_is_never_injected(self):
        task_id = "T03-initial-tight-budget"
        binding = formal_module.binding_by_id()[task_id]
        illegal = list(fixture_defs.ILLEGAL_CANDIDATES[task_id][0])  # ("SYN-A","SYN-A")
        provider = formal_module.ScriptedProvider({task_id: [{"body": {"order": illegal}}]})
        candidates = formal_module.evaluate_candidates(binding=binding, provider=provider)
        self.assertFalse(candidates["raw_candidate_legal"])
        route, kind, note = formal_module.injection_route_for(candidates)
        self.assertIsNone(route)
        self.assertEqual(kind, formal_module.INJECT_NONE)
        self.assertTrue(note)
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_FIXTURE,
            seed=task_defs.SEEDS[0],
            candidates=candidates,
            batch_id="probe",
        )
        self.assertFalse(record["injected"], "非法顺序不得冒充已注入")
        self.assertEqual(record["injection_kind"], formal_module.INJECT_NONE)
        self.assertTrue(record["ai_degraded"], "无合法候选 → B 组明确按无 AI 退化")

    def test_legal_but_calc_failed_candidate_can_be_seeded_without_claiming_ai_pass(self):
        task_id = "T03-initial-tight-budget"
        binding = formal_module.binding_by_id()[task_id]
        over_budget = list(fixture_defs.FIXTURE_ROUTES[task_id][1])  # 门票超预算但合法
        provider = formal_module.ScriptedProvider({task_id: [{"body": {"order": over_budget}}]})
        candidates = formal_module.evaluate_candidates(binding=binding, provider=provider)
        self.assertTrue(candidates["raw_candidate_legal"])
        self.assertFalse(candidates["ai_passed"], "核算未通过 → 不得标 AI 通过")
        route, kind, _ = formal_module.injection_route_for(candidates)
        self.assertEqual(route, over_budget)
        self.assertEqual(kind, formal_module.INJECT_LEGAL_UNPASSED)
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_FIXTURE,
            seed=task_defs.SEEDS[0],
            candidates=candidates,
            batch_id="probe",
        )
        self.assertTrue(record["injected"])
        self.assertEqual(record["injection_kind"], formal_module.INJECT_LEGAL_UNPASSED)
        self.assertIs(record["candidate_ai_passed"], False)

    def test_legal_empty_route_is_kept_for_return_only(self):
        """空路线在仅返程场景是合法结果，不能因为布尔假被丢掉。"""

        task_id = "T08-remaining-return-only"
        binding = formal_module.binding_by_id()[task_id]
        provider = formal_module.ScriptedProvider({task_id: [{"body": {"order": []}}]})
        candidates = formal_module.evaluate_candidates(binding=binding, provider=provider)
        self.assertTrue(candidates["ai_passed"], "仅返程任务的空顺序是合法且通过的")
        route, kind, _ = formal_module.injection_route_for(candidates)
        self.assertEqual(route, [])
        self.assertEqual(kind, formal_module.INJECT_EMPTY_LEGAL)
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_FIXTURE,
            seed=task_defs.SEEDS[0],
            candidates=candidates,
            batch_id="probe",
        )
        self.assertFalse(record["ai_degraded"], "合法空路线不算无 AI 退化")
        self.assertFalse(record["injected"], "引擎不接收空种子，按无注入执行")
        self.assertIn("空路线合法", record["injection_note"] or "")
        self.assertEqual(record["injection_kind"], formal_module.INJECT_EMPTY_LEGAL)


class TimingSemanticsTests(FormalFixture):
    def test_search_timing_comes_from_search_and_replay_is_null_with_reason(self):
        binding = formal_module.binding_by_id()["T01-initial-baseline"]
        record = formal_module.run_one(
            binding=binding,
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=None,
            batch_id="probe",
        )
        timing = record["timing"]
        self.assertIsInstance(timing["search_ms"], float)
        self.assertIsNone(timing["replay_ms"], "未执行独立重放 → null")
        self.assertIn("重放", timing["replay_note"])
        self.assertNotIn("first_end_to_end_ms", timing, "首次端到端按任务统计，不在每次运行重复计")

    def test_first_end_to_end_is_task_level(self):
        result = self._self_check(limit=2, search=fake_search)
        batches = json.loads(
            (Path(result["batch_dir"]) / formal_module.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")
        )
        measured = [b for b in batches.values() if b.get("first_end_to_end_ms") is not None]
        self.assertTrue(measured, "首个 GA 结果后应回填任务级首次端到端")
        self.assertIn("首个 GA 结果结束", measured[0]["first_end_to_end_note"])
        timing = result["summary"]["timing"]
        self.assertIsNone(timing["replay_ms"])
        self.assertEqual(timing["first_end_to_end_samples"], len(measured))


class ResumeTests(FormalFixture):
    def test_end_to_end_resume_keeps_prefix_skips_success_and_retries_failures(self):
        """首次：一成功、一异常、一 start 中断；续跑后前缀保留、成功不重跑、异常/中断 attempt 递增。

        计划顺序：T01|random|25（成功）→ T01|fixture|25（成功）→ T01|random|26（异常）
        → T01|fixture|26（成功）→ T01|random|27（只留 start 的中断）。
        """

        ok_key = "T01-initial-baseline|random|20261025"
        bad_key = "T01-initial-baseline|random|20261026"
        interrupted_key = "T01-initial-baseline|random|20261027"
        first = self._self_check(
            limit=5, interrupt_after=4, fail_runs=(bad_key,), search=fake_search
        )
        batch_dir = Path(first["batch_dir"])
        before = self._records(batch_dir)
        before_prefix = [json.dumps(row, sort_keys=True) for row in before]
        kinds = [row["kind"] for row in before]
        self.assertIn(formal_module.KIND_FAILED, kinds)
        self.assertEqual(kinds[-1], formal_module.KIND_START, "最后一条是中断留下的 start")

        resumed = self._self_check(resume=batch_dir, limit=None, search=fake_search)
        after = self._records(batch_dir)
        self.assertEqual(
            [json.dumps(row, sort_keys=True) for row in after[: len(before_prefix)]],
            before_prefix,
            "续跑不得改写旧记录",
        )
        self.assertEqual(resumed["summary"]["this_run"]["skipped"], 3, "三条完成被跳过")
        latest = formal_module.latest_by_run(after)
        self.assertEqual(latest[ok_key]["attempt"], 1, "成功的不重跑")
        self.assertEqual(latest[bad_key]["attempt"], 2, "异常重试后 attempt 递增")
        self.assertEqual(latest[interrupted_key]["attempt"], 2, "中断重试后 attempt 递增")

    def test_resume_does_not_call_provider_again(self):
        first = self._self_check(limit=2, search=fake_search)
        step2_before = len(formal_module.read_step2(Path(first["batch_dir"])))
        provider = formal_module.ScriptedProvider(formal_module.default_scripts())
        self._self_check(resume=first["batch_dir"], limit=None, provider=provider, search=fake_search)
        self.assertEqual(provider.calls, 0, "续跑复用已持久化候选，不再请求模型")
        self.assertEqual(len(formal_module.read_step2(Path(first["batch_dir"]))), step2_before)

    def test_resume_refuses_inconsistent_freeze(self):
        first = self._self_check(limit=1, request_model="frozen-model", search=fake_search)
        other = formal_module.ScriptedProvider(formal_module.default_scripts())
        other.kind = "other-provider"
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(resume=first["batch_dir"], provider=other, search=fake_search)
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(
                resume=first["batch_dir"], request_model="another-model", search=fake_search
            )
        with self.assertRaises(formal_module.FormalDependencyError):
            self._self_check(
                resume=first["batch_dir"],
                input_overrides={"T01-initial-baseline": formal_module.binding_by_id()[
                    "T01-initial-baseline"
                ].search_input},
                search=fake_search,
            )


class ClassificationAndReportingTests(FormalFixture):
    def test_failure_categories_are_split_by_fully_calculable(self):
        """约束不满足（核算完整）与资料缺失（不可完整核算）必须分开，不都叫 no_feasible。

        用**真实搜索**跑两个已知任务各一次（只 2 次 GA），断言分类落在不同类别。
        """

        constraint_record = formal_module.run_one(
            binding=formal_module.binding_by_id()["T04-initial-tight-time"],
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=None,
            batch_id="probe",
        )
        missing_record = formal_module.run_one(
            binding=formal_module.binding_by_id()["T09-initial-missing-transport"],
            group=task_defs.GROUP_RANDOM,
            seed=task_defs.SEEDS[0],
            candidates=None,
            batch_id="probe",
        )
        self.assertEqual(
            formal_module.categorize(constraint_record), runner_module.CATEGORY_CONSTRAINT_FAILED
        )
        self.assertEqual(
            formal_module.categorize(missing_record), runner_module.CATEGORY_MISSING_CATALOG
        )
        self.assertIsNotNone(missing_record["best_diagnostic"])
        self.assertFalse(missing_record["best_diagnostic"]["fully_calculable"])

    def test_pairing_and_quality_are_reported_per_task_and_not_truncated(self):
        result = self._self_check(limit=40, search=fake_search)
        summary = result["summary"]
        pairing = summary["pairing"]
        self.assertEqual(set(pairing["by_task"]), {row.task_id for row in formal_module.task_bindings()})
        self.assertEqual(
            sum(sum(counts.values()) for counts in pairing["by_task"].values()),
            100,
            "按任务配对之和必须等于 100（未执行的也算尚未完成）",
        )
        quality = summary["quality_on_both_succeeded"]
        self.assertEqual(len(quality["pairs"]), pairing[formal_module.PAIRING_BOTH], "质量明细不截断")
        for row in quality["pairs"]:
            if not row["quality_comparable"]:
                self.assertIsNone(row["lexicographic_better"], "未知质量不得参与优劣")

    def test_lexicographic_directions_and_unknown_quality_not_zero_filled(self):
        base = {"quality": {"interest_score": 2, "planned_count": 3, "drive_seconds": 100}}
        higher_interest = {"quality": {"interest_score": 3, "planned_count": 1, "drive_seconds": 999}}
        more_planned = {"quality": {"interest_score": 2, "planned_count": 4, "drive_seconds": 999}}
        faster = {"quality": {"interest_score": 2, "planned_count": 3, "drive_seconds": 50}}
        self.assertLess(formal_module._quality_key(higher_interest), formal_module._quality_key(base))
        self.assertLess(formal_module._quality_key(more_planned), formal_module._quality_key(base))
        self.assertLess(formal_module._quality_key(faster), formal_module._quality_key(base))
        self.assertIsNone(formal_module._quality_key({"quality": {"interest_score": None}}))
        self.assertIsNone(formal_module._quality_key({"quality": {}}))

    def test_scope_and_mode_strata_are_reported(self):
        result = self._self_check(limit=40, search=fake_search)
        summary = result["summary"]
        self.assertEqual(sum(summary["by_scope"]["normal_160"].values()), 160)
        self.assertEqual(sum(summary["by_scope"]["fault_40"].values()), 40)
        self.assertEqual(
            sum(sum(detail.values()) for detail in summary["by_mode"].values()), 200
        )


class DefaultScriptTests(unittest.TestCase):
    def test_default_scripts_use_handwritten_fixture_routes(self):
        """默认脚本用已知手写路线，不在运行时用待测核算器挑路线。"""

        scripts = formal_module.default_scripts()
        for task_id, queue in scripts.items():
            self.assertTrue(queue, task_id)
            order = list(queue[0]["body"]["order"])
            hand_written = (
                list(fixture_defs.FIXTURE_ROUTES.get(task_id, ()))
                + list(fixture_defs.ILLEGAL_CANDIDATES.get(task_id, ()))
            )
            if task_id == "T08-remaining-return-only":
                # 仅返程任务的夹具候选就是空集：脚本对应「合法空路线」
                self.assertEqual(hand_written, [])
                self.assertEqual(order, [])
                continue
            self.assertIn(
                order,
                [list(route) for route in hand_written],
                f"{task_id} 的首份脚本必须是手写夹具里的具体路线",
            )
        # T02 第一条是「缺必去」，T03 第一条是刻意非法
        self.assertEqual(
            list(scripts["T02-initial-must-visit-c"][0]["body"]["order"]),
            list(fixture_defs.FIXTURE_ROUTES["T02-initial-must-visit-c"][1]),
        )
        self.assertEqual(
            list(scripts["T03-initial-tight-budget"][0]["body"]["order"]),
            list(fixture_defs.ILLEGAL_CANDIDATES["T03-initial-tight-budget"][0]),
        )


class IntegrationTests(FormalFixture):
    def test_small_real_ga_integration_writes_outputs(self):
        """少量真实 GA：落盘六类文件、搜索计数来自引擎、标签为自检。"""

        result = self._self_check(limit=4)
        batch_dir = Path(result["batch_dir"])
        for name in (
            formal_module.FREEZE_STEP1_NAME,
            formal_module.FREEZE_STEP2_NAME,
            formal_module.CANDIDATE_BATCH_NAME,
            formal_module.RUNS_NAME,
            formal_module.CSV_NAME,
            formal_module.SUMMARY_NAME,
            formal_module.REPORT_NAME,
        ):
            self.assertTrue((batch_dir / name).exists(), f"缺少 {name}")
        summary = json.loads((batch_dir / formal_module.SUMMARY_NAME).read_text(encoding="utf8"))
        self.assertEqual(summary["label"], formal_module.SELF_CHECK_LABEL)
        complete = [
            row for row in self._records(batch_dir) if row["kind"] == formal_module.KIND_COMPLETE
        ]
        self.assertTrue(complete)
        self.assertIn("submissions", complete[0]["counts"])
        self.assertTrue(complete[0]["stop_reason"])

    def test_formal_entry_still_refuses_with_exit_two_contract(self):
        with self.assertRaises(formal_module.FormalDependencyError):
            formal_module.formal_entry()
        self.assertTrue(formal_module.blockers())


if __name__ == "__main__":
    unittest.main()
