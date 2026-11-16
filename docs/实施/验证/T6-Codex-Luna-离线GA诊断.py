"""离线真实资料核算/GA诊断；只读候选与已保存路网，不访问数据库、网络或模型。"""

from __future__ import annotations

import copy
import json
from dataclasses import asdict
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
CANONICAL_ROOT = Path(r"D:\ai\gpt-code\毕业设计")
CANDIDATE_PATH = (
    CANONICAL_ROOT
    / "docs"
    / "实施"
    / "T6-准备阶段"
    / "真实景点资料-20261030-审查修订候选.json"
)
SAVED_ROADS_PATH = (
    ROOT
    / "docs"
    / "实施"
    / "证据"
    / "T6-真实资料准备"
    / "dryrun-2026-10-30-review"
    / "编译快照.json"
)

sys.path.insert(0, str(ROOT))

from experiments import realdata as rd  # noqa: E402
from experiments import tasks  # noqa: E402
from routesearch import input_from_dict, run_measured_search  # noqa: E402


def _result_payload(evaluation):
    result = evaluation.result if evaluation is not None else None
    if result is None:
        return None
    return {
        "fully_calculable": result.fully_calculable,
        "formally_passed": result.formally_passed,
        "planned_node_ids": list(result.planned_node_ids),
        "interest_score": result.interest_score,
        "cumulative_ticket_cents": result.cumulative_ticket_cents,
        "total_drive_seconds": result.total_drive_seconds,
        "total_visit_seconds": result.total_visit_seconds,
        "total_rest_seconds": result.total_rest_seconds,
        "conflicts": [asdict(item) for item in result.conflicts],
        "errors": [asdict(item) for item in result.errors],
    }


def _run_payload(outcome):
    diagnostic = outcome.best_diagnostic
    diagnostic_result = diagnostic.result if diagnostic is not None else None
    return {
        "status": outcome.status,
        "stop_reason": outcome.stop_reason,
        "seed": outcome.seed,
        "params": outcome.params.as_dict(),
        "counts": dict(outcome.counts),
        "duration_ms": outcome.duration_ms,
        "best_order": list(outcome.best.route) if outcome.best is not None else [],
        "final_verification": _result_payload(outcome.final_verification),
        "best_diagnostic": None
        if diagnostic is None
        else {
            "order": list(diagnostic.order),
            "rank": diagnostic.rank,
            "fully_calculable": diagnostic.fully_calculable,
            "formally_passed": diagnostic.formally_passed,
            "interest_score": diagnostic.interest_score,
            "adapter_conflicts": [dict(item) for item in diagnostic.adapter_conflicts],
            "calc_conflicts": [
                asdict(item) for item in (diagnostic_result.conflicts if diagnostic_result else ())
            ],
            "calc_errors": [
                asdict(item) for item in (diagnostic_result.errors if diagnostic_result else ())
            ],
        },
    }


def main() -> None:
    resources = json.loads(CANDIDATE_PATH.read_text(encoding="utf-8-sig"))
    saved_roads = json.loads(SAVED_ROADS_PATH.read_text(encoding="utf-8-sig"))
    old_nodes = {node["code"]: node for node in saved_roads["nodes"]}
    for node in resources["nodes"]:
        if node["code"] in old_nodes:
            node["road_anchor"] = old_nodes[node["code"]].get("road_anchor")
    pairs = [
        {
            "from": row["from_node_id"],
            "to": row["to_node_id"],
            "seconds_int": row["duration_seconds"],
            "distance_m_int": row["distance_m"],
            "source_date": row["source_date"],
        }
        for row in saved_roads["transport"]
    ]
    snapshot = rd.compile_snapshot(resources, {"pairs": pairs}, on_date="2026-10-30")
    summer_snapshot = rd.compile_snapshot(
        resources, {"pairs": pairs}, on_date="2026-07-15"
    )
    winter_snapshot = rd.compile_snapshot(
        resources, {"pairs": pairs}, on_date="2026-12-15"
    )
    base_input = rd.search_input_from_snapshot(snapshot)
    base_run = run_measured_search(input_from_dict(base_input), tasks.PARAMS, seed=20261025)

    interest_input = rd.search_input_from_snapshot(snapshot, interest_tags=["历史"])
    interest_run = run_measured_search(
        input_from_dict(interest_input), tasks.PARAMS, seed=20261025
    )
    sample_interest_route = rd.search_input_from_snapshot(
        snapshot, codes=["CS-REAL-10"], interest_tags=["历史"]
    )
    from routesearch.evaluate import RouteEvaluator

    sample_evaluation = RouteEvaluator(input_from_dict(sample_interest_route)).evaluate(
        ("CS-REAL-10",)
    )
    must_only_interest_input = rd.search_input_from_snapshot(
        snapshot,
        codes=["CS-START-PRESET-01"],
        must_visit=["CS-REAL-10"],
        interest_tags=["历史"],
    )
    must_only_interest_eval = RouteEvaluator(
        input_from_dict(must_only_interest_input)
    ).evaluate(("CS-REAL-10",))
    tagged_snapshot = copy.deepcopy(snapshot)
    tagged_node = next(
        node for node in tagged_snapshot["nodes"] if node["code"] == "CS-REAL-10"
    )
    tagged_node["tags"] = ["历史"]
    tagged_node["tags_status"] = "known"
    known_tag_must_input = rd.search_input_from_snapshot(
        tagged_snapshot,
        codes=["CS-START-PRESET-01"],
        must_visit=["CS-REAL-10"],
        interest_tags=["历史"],
    )
    known_tag_must_eval = RouteEvaluator(input_from_dict(known_tag_must_input)).evaluate(
        ("CS-REAL-10",)
    )

    mismatch_input = rd.search_input_from_snapshot(
        summer_snapshot,
        codes=["CS-REAL-19"],
        date="2026-12-15",
    )
    mismatch_eval = RouteEvaluator(input_from_dict(mismatch_input)).evaluate(
        ("CS-REAL-19",)
    )
    same_date_input = rd.search_input_from_snapshot(
        summer_snapshot,
        codes=["CS-REAL-10"],
        date="2026-07-15",
    )
    same_date_eval = RouteEvaluator(input_from_dict(same_date_input)).evaluate(
        ("CS-REAL-10",)
    )
    implicit_date_input = rd.search_input_from_snapshot(
        summer_snapshot,
        codes=["CS-REAL-10"],
    )
    implicit_date_eval = RouteEvaluator(input_from_dict(implicit_date_input)).evaluate(
        ("CS-REAL-10",)
    )
    summer_node19 = next(
        node for node in summer_snapshot["nodes"] if node["code"] == "CS-REAL-19"
    )
    winter_node19 = next(
        node for node in winter_snapshot["nodes"] if node["code"] == "CS-REAL-19"
    )
    resolved_july = rd.resolve_window(
        next(node for node in resources["nodes"] if node["code"] == "CS-REAL-19"),
        on_date="2026-07-15",
    )
    resolved_december = rd.resolve_window(
        next(node for node in resources["nodes"] if node["code"] == "CS-REAL-01"),
        on_date="2026-12-15",
    )
    payload = {
        "input_version": resources["version"],
        "compiled_version": snapshot["dataset"]["key"],
        "road_source": "saved real OSRM snapshot; directed legs only; no network",
        "database_or_model_called": False,
        "candidate_count": len(base_input["candidate_ids"]),
        "searchable_ids": base_input["searchable_ids"],
        "excluded": base_input["excluded"],
        "must_only_interest_after_required_injection": {
            "candidate_ids": must_only_interest_input["candidate_ids"],
            "must_visit_ids": must_only_interest_input["must_visit_ids"],
            "adapter_conflicts": must_only_interest_input["adapter_conflicts"],
            "unknown_tag_formally_passed": must_only_interest_eval.formally_passed,
            "unknown_tag_interest_score": must_only_interest_eval.interest_score,
            "known_tag_formally_passed": known_tag_must_eval.formally_passed,
            "known_tag_interest_score": known_tag_must_eval.interest_score,
        },
        "date_contract": {
            "summer_compiled_date": summer_snapshot["dataset"]["applicable_date"],
            "winter_compiled_date": winter_snapshot["dataset"]["applicable_date"],
            "summer_19_last_entry_sod": summer_node19["last_entry_sod"],
            "winter_19_last_entry_sod": winter_node19["last_entry_sod"],
            "cross_date_request": mismatch_input["date"],
            "cross_date_adapter_conflicts": mismatch_input["adapter_conflicts"],
            "cross_date_formally_passed": mismatch_eval.formally_passed,
            "same_date_formally_passed": same_date_eval.formally_passed,
            "implicit_date": implicit_date_input["date"],
            "implicit_date_formally_passed": implicit_date_eval.formally_passed,
        },        "seasonal_window_checks": {
            "CS-REAL-19_2026-07-15_last_entry_sod": resolved_july["last_entry_sod"],
            "CS-REAL-01_2026-12-15_status": resolved_december["status"],
            "CS-REAL-01_2026-12-15_windows": resolved_december["windows"],
        },
        "available_with_empty_interest": _run_payload(base_run.outcome),
        "nonempty_interest": {
            "requested": interest_input["interest_tags"],
            "known_tag_nodes": sum(
                node.get("tags_status") == "known" for node in snapshot["nodes"]
            ),
            "adapter_conflicts": interest_input["adapter_conflicts"],
            "run": _run_payload(interest_run.outcome),
            "one_route_probe": {
                "order": list(sample_evaluation.order),
                "formally_passed": sample_evaluation.formally_passed,
                "adapter_conflicts": [dict(item) for item in sample_evaluation.adapter_conflicts],
                "calc_conflicts": [
                    asdict(item)
                    for item in (
                        sample_evaluation.result.conflicts if sample_evaluation.result else ()
                    )
                ],
            },
        },
    }
    print(json.dumps(payload, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()