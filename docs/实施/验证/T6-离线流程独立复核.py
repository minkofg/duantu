"""少量真实GA验证冻结配置、异常/中断续跑与零预算；不调用真实API。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

IMPLEMENTATION = Path(r"D:\ai\deepseek\毕业设计")
OUTPUT = (Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else
          Path(__file__).resolve().parents[1] / "证据" / "T6-离线流程独立复核")
sys.path.insert(0, str(IMPLEMENTATION))

from experiments import formal as f, tasks
from routesearch import SearchParams, run_measured_search


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    requested_model = "independent-request-model"
    generation = {"temperature": 0.37, "max_tokens": 123}
    provider = f.ScriptedProvider(f.default_scripts(), served_model="independent-served-model")
    original_seeds = tuple(tasks.SEEDS)
    first_task = tasks.TASKS[0].task_id
    failed_key = f"{first_task}|random|{original_seeds[0]}"

    first = f.self_check(
        out_root=OUTPUT, provider=provider, limit=3, interrupt_after=2,
        fail_runs=(failed_key,), request_model=requested_model, generation_params=generation,
    )
    batch = Path(first["batch_dir"])
    first_freeze = (batch / f.FREEZE_STEP1_NAME).read_bytes()
    old_prefix = (batch / f.RUNS_NAME).read_bytes()
    old_responses = (batch / f.FREEZE_STEP2_NAME).read_bytes()
    candidates_before = json.loads((batch / f.CANDIDATE_BATCH_NAME).read_text(encoding="utf8"))
    frozen = f.read_step1(batch)
    assert first["summary"]["this_run"]["executed"] == 1
    assert first["summary"]["this_run"]["failed"] == 1
    assert all(r["requested_model"] == requested_model for r in provider.seen_requests)
    assert all(r["generation_params"] == generation for r in provider.seen_requests)
    assert all(r["messages"][0]["content"] == frozen["prompt"]["system_prompt"]
               for r in provider.seen_requests)
    assert any("MUST_VISIT_MISSING" in json.dumps(r["messages"], ensure_ascii=False)
               for r in provider.seen_requests if r["attempt"] == 2)

    search_calls = []

    def observed_search(search_input, params, *, seed):
        search_calls.append({"seed": seed, "params": params.as_dict()})
        return run_measured_search(search_input, params, seed=seed)

    # 当前默认值故意改变；本批仍必须使用冻结值，且不重新构造当前任务集。
    with patch.object(tasks, "PARAMS", SearchParams(population=12)), \
         patch.object(tasks, "SEEDS", (999,)), patch.object(tasks, "TASKS", ()):
        resumed = f.self_check(resume=batch, limit=2, search=observed_search)

    assert resumed["summary"]["this_run"]["executed"] == 2
    assert resumed["summary"]["this_run"]["failed"] == 0
    assert resumed["summary"]["this_run"]["skipped"] == 1
    assert [r["seed"] for r in search_calls] == list(original_seeds[:2])
    assert all(r["params"] == frozen["params"] for r in search_calls)
    assert (batch / f.FREEZE_STEP1_NAME).read_bytes() == first_freeze
    assert (batch / f.RUNS_NAME).read_bytes().startswith(old_prefix)
    assert (batch / f.FREEZE_STEP2_NAME).read_bytes() == old_responses
    records = f.read_records(batch / f.RUNS_NAME)
    latest = f.latest_by_run(records)
    assert latest[failed_key]["attempt"] == 2
    interrupted_key = f"{first_task}|random|{original_seeds[1]}"
    assert latest[interrupted_key]["attempt"] == 2
    assert sum(r["kind"] == "complete" and r["run_key"] ==
               f"{first_task}|fixture|{original_seeds[0]}" for r in records) == 1
    candidates_after = json.loads((batch / f.CANDIDATE_BATCH_NAME).read_text(encoding="utf8"))
    assert candidates_before[first_task]["first_end_to_end_ms"] is not None
    assert candidates_after[first_task]["first_end_to_end_ms"] == \
        candidates_before[first_task]["first_end_to_end_ms"]
    assert resumed["summary"]["denominator"]["planned_logical_runs"] == 200
    assert resumed["summary"]["denominator"]["recorded_logical_runs"] == 3

    blocked = f.ScriptedProvider(f.default_scripts(), budget_calls=0)
    zero = f.self_check(out_root=OUTPUT, provider=blocked, limit=2)
    zero_batch = Path(zero["batch_dir"])
    assert blocked.calls == 0
    assert f.read_step2(zero_batch) == []
    assert zero["summary"]["ai_evaluation"]["attempt_level_denominator"] == 0
    assert zero["summary"]["ai_evaluation"]["not_requested_reasons"]
    assert zero["summary"]["this_run"]["executed"] == 2
    assert zero["summary"]["this_run"]["failed"] == 0
    assert all(row["attempt_count"] == 0 for row in
               json.loads((zero_batch / f.CANDIDATE_BATCH_NAME).read_text(encoding="utf8")).values())

    report = {
        "passed": True,
        "label": f.SELF_CHECK_LABEL,
        "ordinary_batch": str(batch),
        "zero_budget_batch": str(zero_batch),
        "actual_ga_calls": 5,
        "request_values_received": True,
        "feedback_received": True,
        "frozen_params_and_seeds_used_after_defaults_changed": True,
        "resume_attempts_incremented_old_prefix_retained": True,
        "completed_run_not_repeated": True,
        "candidate_responses_not_repeated": True,
        "first_timing_preserved": True,
        "zero_budget_calls_and_attempts": 0,
        "zero_budget_ga_completed": 2,
        "real_model_or_map_calls": 0,
    }
    (OUTPUT / "独立复核.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
