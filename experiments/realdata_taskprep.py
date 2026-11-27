"""Prepare reviewable v9/v9.1 real-data task bindings without starting a formal run.

The source snapshot is fixed to 2026-10-31. This module reuses the accepted
realdata adapter, TaskBinding/InputBinding serialization, the existing binding
recovery helper, and the shared RouteEvaluator. It never requests a model, reads
the main database, calls OSRM, creates a formal freeze, or runs the 200-run plan.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from experiments import realdata
from experiments.formal import InputBinding, TaskBinding, bindings_from_freeze
from experiments.tasks import SEEDS, TaskSpec
from routesearch import MODE_INITIAL, MODE_REMAINING, RouteEvaluator, SearchParams, input_from_dict, input_to_dict
from routesearch import run_measured_search
from routesearch.serialize import execution_to_dict
from tripcalc import ExecutionSnapshot, Money, Payment, VisitRecord


DOCS_ROOT = (Path(__file__).resolve().parents[1] / 'data/real/changsha')
SOURCE_FILES = {
    "review_candidate": DOCS_ROOT / "真实景点资料-20261031.7.1-review.json",
    "compiled_snapshot": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-编译快照.json",
    "catalog_projection": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-catalog导入预览.json",
    "source_table": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-资料来源表.csv",
    "matrix": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-有向交通矩阵.json",
    "availability": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-日期可用性.json",
    "member_stats": DOCS_ROOT / "REAL-DS-CS-2026-10-31.7.1-review-字段缺项与规划统计.json",
}
SOURCE_DATE = "2026-10-31"
DATASET_KEY = "REAL-DS-CS/2026-10-31.7.1-review"
ORIGIN = "CS-START-PRESET-01"
PACKAGE_LABEL = "真实资料任务准备，非正式实验结果"
DEFAULT_PACKAGE_DIR = Path(__file__).resolve().parent / "artifacts" / "REAL-DS-CS-2026-10-31-v9-offline-task-preparation"
V91_PACKAGE_DIR = Path(__file__).resolve().parent / "artifacts" / "REAL-DS-CS-2026-10-31-v9.1-offline-task-preparation"


def _completed_visit(node_id: str, arrive: int, start: int, leave: int) -> VisitRecord:
    return VisitRecord(node_id=node_id, arrive_sod=arrive, visit_start_sod=start, leave_sod=leave, result="completed")


def _execution_one_place() -> dict:
    visit = _completed_visit("CS-REAL-01", 35874, 35874, 46674)
    execution = ExecutionSnapshot(
        current_sod=46674,
        current_location_id="CS-REAL-01",
        visits=(visit,),
        payments=(Payment("CS-REAL-01", Money.known(20000)),),
    )
    return execution_to_dict(execution)


def _execution_two_places() -> dict:
    execution = ExecutionSnapshot(
        current_sod=58189,
        current_location_id="CS-REAL-08",
        visits=(
            _completed_visit("CS-REAL-01", 35874, 35874, 46674),
            _completed_visit("CS-REAL-08", 49189, 49189, 58189),
        ),
        payments=(
            Payment("CS-REAL-01", Money.known(20000)),
            Payment("CS-REAL-08", Money.known(8000)),
        ),
    )
    return execution_to_dict(execution)


def task_definitions() -> tuple[dict[str, Any], ...]:
    """Ten human-defined task contracts and reference routes; no GA/model results are read."""

    execution_one = _execution_one_place()
    execution_two = _execution_two_places()
    return (
        {
            "spec": TaskSpec(
                task_id="T01-initial-baseline",
                title="真实初始基线：多候选、必去长沙市靖港古镇景区、宽松预算",
                mode=MODE_INITIAL,
                expectation_kind="closed_loop",
                expectation="候选含主题娱乐、古镇、动物园和公园；CS-REAL-08（长沙市靖港古镇景区）必去，50,000分预算覆盖全部候选票价。人工参考路线只游览靖港古镇景区并当天返回。",
                searchable=("CS-REAL-01", "CS-REAL-08", "CS-REAL-10", "CS-REAL-32"),
                must_visit=("CS-REAL-08",),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=50000,
                interests=(),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-08", "CS-REAL-10", "CS-REAL-32"),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-08",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 49109,
                "expected_drive_seconds": 5009,
                "expected_visit_seconds": 9000,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 8000,
                "expected_cumulative_cents": 8000,
                "expected_interest_score": 0,
                "basis": "09:45 + origin→08 2439秒 + 研究者建议时长9000秒 + 08→origin 2570秒 = 13:38:29；票价8000分。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T02-initial-must-visit-c",
                title="真实兴趣与必去：红色文化/自然公园",
                mode=MODE_INITIAL,
                expectation_kind="must_visit",
                expectation="CS-REAL-32 湖南烈士公园为必去；兴趣标签为红色文化与自然，均来自该节点的研究者分类。",
                searchable=("CS-REAL-01", "CS-REAL-32"),
                must_visit=("CS-REAL-32",),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=10000,
                interests=("红色文化", "自然"),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-32"),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-32",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 43190,
                "expected_drive_seconds": 890,
                "expected_visit_seconds": 7200,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 0,
                "expected_interest_score": 2,
                "basis": "CS-REAL-32 匹配红色文化、自然两项；09:45 + 448秒 + 7200秒游览 + 442秒返程 = 11:59:50。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T03-initial-tight-budget",
                title="真实紧预算：候选票价总和超额且存在可行子集",
                mode=MODE_INITIAL,
                expectation_kind="tight_budget",
                expectation="候选 CS-REAL-01/08/10/32 的成人基础票合计32,000分，预算10,000分；CS-REAL-32 必去且免费，至少存在该单点可行子集。",
                searchable=("CS-REAL-01", "CS-REAL-08", "CS-REAL-10", "CS-REAL-32"),
                must_visit=("CS-REAL-32",),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=10000,
                interests=(),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-08", "CS-REAL-10", "CS-REAL-32"),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-32",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 43190,
                "expected_drive_seconds": 890,
                "expected_visit_seconds": 7200,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 0,
                "expected_interest_score": 0,
                "candidate_ticket_sum_cents": 32000,
                "feasible_subset": ["CS-REAL-32"],
                "basis": "基础票 20,000+8,000+4,000+0=32,000分；人工子集 CS-REAL-32 为0分且闭环用时2:14:50。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T04-initial-tight-time",
                title="真实半日紧时限：09:45出发、13:00截止",
                mode=MODE_INITIAL,
                expectation_kind="tight_time",
                expectation="13:00 是明确半日返程截止，不按GA结果调整。CS-REAL-32 必去；可选长沙世界之窗使两点完整游览至少约5.5小时，人工参考路线只完成公园后返程。",
                searchable=("CS-REAL-01", "CS-REAL-32"),
                must_visit=("CS-REAL-32",),
                depart_sod=35100,
                deadline_sod=46800,
                budget_cents=50000,
                interests=(),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-32"),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-32",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 43190,
                "expected_drive_seconds": 890,
                "expected_visit_seconds": 7200,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 0,
                "expected_interest_score": 0,
                "full_pair_routes": {
                    "32_then_01_seconds": 19768,
                    "01_then_32_seconds": 19804,
                    "deadline_sod": 46800,
                },
                "basis": "半日截止来自可复核用户时间条件；公园单点11:59:50可行，两景点的两个顺序均超过13:00。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T05-initial-rest-noon",
                title="真实固定休息：09:00—09:30只在预设起点",
                mode=MODE_INITIAL,
                expectation_kind="rest",
                expectation="CS-REAL-32 必去并可访问；其场馆休息许可仍未知，固定休息只安排在资料明确允许的研究预设起点。",
                searchable=("CS-REAL-32",),
                must_visit=("CS-REAL-32",),
                depart_sod=32400,
                deadline_sod=64800,
                budget_cents=10000,
                interests=("自然",),
                rests=((32400, 34200, "研究预设起点固定休息"),),
            ),
            "snapshot_codes": ("CS-REAL-32",),
            "rest_ids": (ORIGIN,),
            "reference_variable_order": ("CS-REAL-32",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 42290,
                "expected_drive_seconds": 890,
                "expected_visit_seconds": 7200,
                "expected_rest_seconds": 1800,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 0,
                "expected_interest_score": 1,
                "applied_rest_ids": [ORIGIN],
                "basis": "起点休息09:00—09:30，随后448秒到公园、完整游览7200秒、442秒返程，11:44:50结束；访问休息许可未知的公园本身不阻断。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T06-initial-reservation",
                title="真实预约：湖南美术馆本次日期用户已确认",
                mode=MODE_INITIAL,
                expectation_kind="reservation",
                expectation="CS-REAL-26 资料显示需预约；本场景显式假定用户已为2026-10-31确认预约。这是任务输入假设，不是在线凭证。",
                searchable=("CS-REAL-26",),
                must_visit=("CS-REAL-26",),
                depart_sod=32400,
                deadline_sod=64800,
                budget_cents=10000,
                interests=("艺术",),
                reservations=("CS-REAL-26",),
            ),
            "snapshot_codes": ("CS-REAL-26",),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-26",),
            "manual": {
                "expected_formally_passed": True,
                "expected_finish_sod": 38904,
                "expected_drive_seconds": 1104,
                "expected_visit_seconds": 5400,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 0,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 0,
                "expected_interest_score": 1,
                "assumed_reservation_confirmation": {"date": SOURCE_DATE, "codes": ["CS-REAL-26"], "is_online_booking": False},
                "basis": "用户场景明确给出本次日期预约确认；09:00 + 509秒 + 5400秒游览 + 595秒返程 = 10:48:24。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T07-remaining-normal",
                title="真实剩余规划：世界之窗已完成并已付费",
                mode=MODE_REMAINING,
                expectation_kind="remaining",
                expectation="CS-REAL-01 已完成并确认支付20,000分；当前时刻等于离场时刻。未来必去仅CS-REAL-08，计算应累计已付20,000分和未来8,000分，且01不得进入未来顺序。执行数据为明确的任务场景假设。",
                searchable=("CS-REAL-08",),
                must_visit=("CS-REAL-08",),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=30000,
                interests=(),
                execution=_execution_one_place(),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-08"),
            "searchable_override": ("CS-REAL-08",),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-08",),
            "manual": {
                "expected_formally_passed": True,
                "expected_full_route": ["CS-REAL-08"],
                "expected_finish_sod": 60759,
                "expected_drive_seconds": 5085,
                "expected_visit_seconds": 9000,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 20000,
                "expected_future_due_cents": 8000,
                "expected_cumulative_cents": 28000,
                "expected_interest_score": 0,
                "completed_not_in_future_order": "CS-REAL-01",
                "basis": "已完成01离场12:57:54；01→08 2515秒，完整游览9000秒，08→起点2570秒，16:52:39结束；已付20,000+未来8,000=28,000分。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T08-remaining-return-only",
                title="真实仅返程：世界之窗和靖港均已完成",
                mode=MODE_REMAINING,
                expectation_kind="return_only",
                expectation="01与08均已完成并分别确认支付20,000分和8,000分；当前无活动、无未完成必去、可变候选为空，累计预算通过，输出仅从08返程。执行事实为明确的任务场景假设。",
                searchable=(),
                must_visit=(),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=30000,
                interests=(),
                execution=_execution_two_places(),
            ),
            "snapshot_codes": ("CS-REAL-01", "CS-REAL-08"),
            "searchable_override": (),
            "rest_ids": (),
            "reference_variable_order": (),
            "manual": {
                "expected_formally_passed": True,
                "expected_full_route": [],
                "expected_return_only": True,
                "expected_finish_sod": 60759,
                "expected_drive_seconds": 2570,
                "expected_visit_seconds": 0,
                "expected_rest_seconds": 0,
                "expected_paid_cents": 28000,
                "expected_future_due_cents": 0,
                "expected_cumulative_cents": 28000,
                "expected_interest_score": 0,
                "completed_not_in_future_order": ["CS-REAL-01", "CS-REAL-08"],
                "basis": "16:09:49从08离场且无当前活动；08→起点2570秒，16:52:39结束；已付28,000分，未来应付0，预算30,000分。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T09-initial-missing-transport",
                title="真实故障诊断：任务副本移除32→01方向",
                mode=MODE_INITIAL,
                expectation_kind="missing_catalog",
                expectation="固定前缀32、剩余必去01使路线必经原有方向 CS-REAL-32→CS-REAL-01。只在本任务输入副本移除该方向；不得补直线或固定速度。",
                searchable=("CS-REAL-01",),
                must_visit=("CS-REAL-32", "CS-REAL-01"),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=50000,
                interests=(),
                fixed_order=("CS-REAL-32",),
            ),
            "snapshot_codes": ("CS-REAL-32", "CS-REAL-01"),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-01",),
            "fault": "remove_directed_leg",
            "manual": {
                "expected_formally_passed": False,
                "expected_full_route": ["CS-REAL-32", "CS-REAL-01"],
                "expected_conflict_reason": "任务路线必须经过被人工移除的CS-REAL-32→CS-REAL-01有向路段；无完整核算依据，不补0秒或直线距离。",
                "basis_if_leg_present": "该固定顺序原始矩阵路线用时5:29:28，2026-10-31时窗内；失败应由本任务副本的单向缺路导致。",
            },
        },
        {
            "spec": TaskSpec(
                task_id="T10-initial-unknown-price",
                title="真实故障诊断：任务副本将公园票价改为unknown",
                mode=MODE_INITIAL,
                expectation_kind="unknown_price",
                expectation="CS-REAL-32 必去；只在任务输入副本把原已知0分修改为票价状态unknown且金额null。未知费用不得按0分通过。",
                searchable=("CS-REAL-32",),
                must_visit=("CS-REAL-32",),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=10000,
                interests=(),
            ),
            "snapshot_codes": ("CS-REAL-32",),
            "rest_ids": (),
            "reference_variable_order": ("CS-REAL-32",),
            "fault": "set_ticket_unknown",
            "manual": {
                "expected_formally_passed": False,
                "expected_full_route": ["CS-REAL-32"],
                "expected_conflict_reason": "必去节点票价状态为unknown、金额null；本任务不能产生已知0分的预算结论。",
                "basis_if_known": "若源记录未注入故障，单点路线票价0分，返程预计11:59:50；该推算只说明注入的字段，不作为T10通过预期。",
            },
        },
    )


def load_source_bundle() -> dict[str, Any]:
    missing = [str(path) for path in SOURCE_FILES.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError("缺少已验收v7.1离线资料：" + "；".join(missing))
    bundle = {key: json.loads(path.read_text(encoding="utf-8")) for key, path in SOURCE_FILES.items() if path.suffix == ".json"}
    snapshot = bundle["compiled_snapshot"]
    if snapshot.get("dataset", {}).get("key") != DATASET_KEY:
        raise ValueError("编译快照数据集版本不匹配，拒绝构造v9任务")
    if snapshot.get("dataset", {}).get("applicable_date") != SOURCE_DATE:
        raise ValueError("编译快照适用日期不是2026-10-31，拒绝跨日期复用")
    codes = tuple(bundle["member_stats"].get("field_calculable_codes_on_source_date") or ())
    if len(codes) != 20 or len(set(codes)) != 20:
        raise ValueError("v7.1源日期可核算成员不是20个不同身份，拒绝扩大或静默缩小分母")
    if "CS-REAL-29" in codes or "CS-REAL-31" in codes:
        raise ValueError("自驾排除29或重复身份31出现在可核算成员中")
    if len(snapshot.get("transport") or []) != 812:
        raise ValueError("已验收编译快照的路段条数不是812；本批不重采/补算矩阵")
    bundle["eligible_codes"] = codes
    return bundle


def _input_payload(
    snapshot: dict,
    spec: TaskSpec,
    *,
    snapshot_codes: tuple[str, ...],
    rest_ids: tuple[str, ...],
) -> tuple[dict, dict]:
    rest_intervals = [
        {"start_sod": int(start), "end_sod": int(end), "label": str(label)}
        for start, end, label in spec.rests
    ]
    raw = realdata.search_input_from_snapshot(
        snapshot,
        codes=snapshot_codes,
        date=SOURCE_DATE,
        depart_sod=spec.depart_sod,
        deadline_sod=spec.deadline_sod,
        budget_cents=spec.budget_cents,
        must_visit=spec.must_visit,
        interest_tags=spec.interests,
        origin_id=ORIGIN,
        rest_ids=rest_ids,
        rest_intervals=rest_intervals,
        confirmed_reservation_ids=spec.reservations,
    )
    adapter_context = {
        "requested_snapshot_codes": list(snapshot_codes),
        "requested_rest_ids": list(rest_ids),
        "confirmed_reservation_ids": list(spec.reservations),
        "rest_intervals": rest_intervals,
        "excluded": list(raw.get("excluded") or []),
        "adapter_conflicts": list(raw.get("adapter_conflicts") or []),
        "node_blocks": [[str(code), dict(block)] for code, block in (raw.get("node_blocks") or [])],
        "adapter_notes": list(raw.get("adapter_notes") or []),
        "applied_rest_ids": list(raw.get("applied_rest_ids") or []),
        "applied_node_upper_bounds": dict(raw.get("applied_node_upper_bounds") or {}),
    }

    raw["mode"] = spec.mode
    raw["date"] = SOURCE_DATE
    raw["request_id"] = f"v9-offline-preparation:{spec.task_id}"
    raw["candidate_ids"] = list(spec.full_candidates)
    raw["must_visit_ids"] = list(spec.must_visit)
    raw["fixed_order"] = list(spec.fixed_order)
    raw["reservation_ids"] = list(spec.reservations)
    raw["rest_intervals"] = rest_intervals
    raw["execution"] = copy.deepcopy(spec.execution)

    # Completed visits are context nodes, not future genes. Empty T08 remains truly empty.
    if spec.task_id != "T10-initial-unknown-price":
        raw["searchable_ids"] = list(spec.searchable)
    # T10 intentionally preserves the adapter's empty searchable set after unknown-price exclusion.

    search_input = input_from_dict(raw)
    return input_to_dict(search_input), adapter_context


def _task_binding_rows(bundle: dict[str, Any]) -> tuple[list[dict], dict[str, dict], dict[str, Any]]:
    snapshot = bundle["compiled_snapshot"]
    original_snapshot = copy.deepcopy(snapshot)
    dataset_path = str(SOURCE_FILES["compiled_snapshot"])
    source_note = (
        "v7.1 reviewed 2026-10-31 compiled snapshot; selected per source-date field_calculable_codes; "
        "source dataset planning_ready remains false; only the 20 reviewed distinct attractions and research origin "
        "are bound. Matrix is existing static OSM/local OSRM; no AMap routing data."
    )
    input_binding = InputBinding(
        kind="real",
        dataset_id=DATASET_KEY,
        dataset_path=dataset_path,
        source_declaration=source_note,
        planning_allowed=True,
        note="任务级审定子集；不是把整个源数据集 planning_ready 改为 true。",
    )
    rows: list[dict] = []
    definitions: dict[str, dict] = {}
    for definition in task_definitions():
        spec = definition["spec"]
        task_snapshot = copy.deepcopy(snapshot)
        fault_point: dict = {}
        fault_note = ""
        fault_kind = ""
        fault = definition.get("fault")
        if fault == "remove_directed_leg":
            source = "CS-REAL-32"
            target = "CS-REAL-01"
            matches = [row for row in task_snapshot["transport"]
                       if row["from_node_id"] == source and row["to_node_id"] == target]
            if len(matches) != 1:
                raise ValueError(f"T09故障点在原始v7.1快照中不是唯一有向路段：{source}->{target}")
            original_leg = copy.deepcopy(matches[0])
            task_snapshot["transport"] = [row for row in task_snapshot["transport"]
                                           if not (row["from_node_id"] == source and row["to_node_id"] == target)]
            fault_kind = "artificial_removed_directed_leg"
            fault_note = "仅在T09任务快照副本移除已有真实方向；非原始资料缺失，不回写源矩阵。"
            fault_point = {
                "kind": "removed_directed_leg",
                "from_node_id": source,
                "to_node_id": target,
                "original_leg": original_leg,
                "required_by": "fixed_order CS-REAL-32 plus must-visit CS-REAL-01",
                "removed_from_task_copy_only": True,
            }
        elif fault == "set_ticket_unknown":
            node = next((row for row in task_snapshot["nodes"] if row["code"] == "CS-REAL-32"), None)
            if node is None:
                raise ValueError("T10故障点CS-REAL-32不在输入快照中")
            before = {
                "ticket_price_status": node.get("ticket_price_status"),
                "ticket_price_cents": node.get("ticket_price_cents"),
                "ticket_type_scope": node.get("ticket_type_scope"),
            }
            node["ticket_price_status"] = "unknown"
            node["ticket_price_cents"] = None
            fault_kind = "artificial_unknown_ticket_price"
            fault_note = "仅在T10任务快照副本把已知价格改为unknown/null；非原始资料缺失，不回写源资料。"
            fault_point = {
                "kind": "unknown_ticket_price",
                "node_id": "CS-REAL-32",
                "original": before,
                "injected": {"ticket_price_status": "unknown", "ticket_price_cents": None},
                "removed_from_task_copy_only": True,
            }

        input_payload, adapter_context = _input_payload(
            task_snapshot,
            spec,
            snapshot_codes=tuple(definition["snapshot_codes"]),
            rest_ids=tuple(definition["rest_ids"]),
        )
        search_input = input_from_dict(input_payload)
        stratum = "fault" if fault else ("remaining_normal" if spec.mode == MODE_REMAINING else "initial_normal")
        binding = TaskBinding(
            task_id=spec.task_id,
            stratum=stratum,
            binding=input_binding,
            search_input=search_input,
            fault_injected=bool(fault),
            fault_kind=fault_kind,
            fault_note=fault_note,
            fault_point=fault_point,
            spec_def=spec,
        )
        serialized = binding.as_dict()
        row = {
            "task_binding": serialized,
            "reference_variable_order": list(definition["reference_variable_order"]),
            "full_reference_order": list(spec.fixed_order) + list(definition["reference_variable_order"]),
            "manual_expectation": copy.deepcopy(definition["manual"]),
            "adapter_context": adapter_context,
            "snapshot_copy_fault": fault_point,
        }
        rows.append(row)
        definitions[spec.task_id] = definition

    if snapshot != original_snapshot:
        raise AssertionError("任务构造改写了载入的v7.1源快照")
    return rows, definitions, bundle


def _member_source_rows(bundle: dict[str, Any]) -> list[dict]:
    selected = set(bundle["eligible_codes"])
    raw_nodes = {str(node["code"]): node for node in bundle["review_candidate"]["nodes"]}
    compiled_nodes = {str(node["code"]): node for node in bundle["compiled_snapshot"]["nodes"]}
    members = []
    for code in bundle["eligible_codes"]:
        candidate = raw_nodes[code]
        node = compiled_nodes[code]
        members.append({
            "code": code,
            "name": node.get("name"),
            "selection_basis": "v7.1 field_calculable_codes_on_source_date for 2026-10-31, also in the v8-accepted 20-member subset",
            "date_scope": SOURCE_DATE,
            "compiled_fields": {
                key: node.get(key) for key in (
                    "ticket_price_status", "ticket_price_cents", "ticket_type_scope",
                    "visit_duration_status", "visit_duration_seconds", "duration_source_kind",
                    "open_window_status", "open_windows", "closure_rules", "last_entry_status",
                    "last_entry_sod", "requires_reservation", "requires_reservation_status",
                    "rest_allowed", "rest_allowed_status", "tags", "tags_status", "position",
                    "road_anchor", "self_drive_eligibility", "duplicate_identity",
                )
            },
            "review_source_record": candidate,
            "scope_note": "position is a WGS84 venue/area reference, not an entrance; visit duration is a researcher parameter; venue rest permission remains unknown where source says unknown",
        })
    if len(members) != 20 or {item["code"] for item in members} != selected:
        raise AssertionError("成员来源表与日期可核算20个编码不一致")
    return members


def build_preparation(*, revision: str = "v9") -> dict[str, Any]:
    bundle = load_source_bundle()
    rows, definitions, bundle = _task_binding_rows(bundle)
    member_rows = _member_source_rows(bundle)
    specs = [row["task_binding"]["spec"] for row in rows]
    task_ids = [item["task_id"] for item in specs]
    if len(task_ids) != 10 or len(set(task_ids)) != 10:
        raise AssertionError("真实任务绑定必须按T01—T10恰为10项")
    strata = [row["task_binding"]["stratum"] for row in rows]
    if strata.count("initial_normal") != 6 or strata.count("remaining_normal") != 2 or strata.count("fault") != 2:
        raise AssertionError("任务层级必须保持初始6、剩余2、故障2")
    if sum(row["task_binding"]["fault_injected"] for row in rows) != 2:
        raise AssertionError("仅T09/T10可设置人工故障注入")

    params = SearchParams().as_dict()
    return {
        "task_rows": rows,
        "task_definitions": definitions,
        "members": member_rows,
        "manifest": {
            "package_label": PACKAGE_LABEL,
            "package_id": f"REAL-DS-CS-2026-10-31-{revision}-offline-task-preparation",
            "preparation_revision": revision,
            "revision_note": (
                "CS-REAL-08名称修正为长沙市靖港古镇景区；全部输入、票价、研究者时长、日期、来源、选定成员与矩阵沿用原场景。"
                if revision == "v9.1"
                else ""
            ),
            "status": "prepared_for_review_only",
            "registered_formal_experiment": False,
            "formal_first_step_freeze": False,
            "formal_digest_obligation": {
                "status": (
                    "not_implemented_historical_v9"
                    if revision == "v9"
                    else "formal_v10_snapshot_required"
                ),
                "note": (
                    "Historical v9 offline preparation only; its original status is retained."
                    if revision == "v9"
                    else "v9.1 is still only a preparation package. Formal v10 registration creates the source/material/input copies and direct comparisons required by freeze-method revision v2; this field is not a digest claim."
                ),
            },
            "candidate_model_requests": 0,
            "formal_runs_executed": 0,
            "source_dataset": {
                "key": DATASET_KEY,
                "title": bundle["compiled_snapshot"]["dataset"]["title"],
                "source_date": bundle["compiled_snapshot"]["dataset"]["source_date"],
                "applicable_date": bundle["compiled_snapshot"]["dataset"]["applicable_date"],
                "source_planning_ready": bundle["compiled_snapshot"]["dataset"]["planning_ready"],
                "license_reference": bundle["compiled_snapshot"]["dataset"].get("license_reference", ""),
            },
            "selected_member_count": 20,
            "selected_origin": ORIGIN,
            "excluded_identities": {
                "CS-REAL-29": "self-drive access unsupported; not in the matrix or task candidates",
                "CS-REAL-31": "duplicate of CS-REAL-04; not a distinct venue and not in the matrix or task candidates",
            },
            "matrix": {
                "source_file": str(SOURCE_FILES["matrix"]),
                "compiled_snapshot_leg_records": len(bundle["compiled_snapshot"]["transport"]),
                "source_name": "OSM / local OSRM v26.10.0",
                "source_date": "2026-10-30 and 2026-10-31 per saved directional record",
                "static_estimate_only": True,
                "amap_traffic_data_used": False,
                "recomputed": False,
                "fallback_used": False,
            },
            "task_plan": {
                "task_count": 10,
                "normal_count": 8,
                "fault_count": 2,
                "initial_normal_count": 6,
                "remaining_normal_count": 2,
                "planned_logical_runs": 200,
                "normal_planned_runs": 160,
                "fault_planned_runs": 40,
                "groups": ["random", "fixture"],
                "seeds": list(SEEDS),
                "search_params": params,
                "status": "planned_only_not_executed",
            },
            "source_files": {key: str(value) for key, value in SOURCE_FILES.items()},
            "task_ids": task_ids,
            "preparation_snapshot_note": (
                "The preparation snapshot stores TaskBinding.as_dict() inputs and can be read by bindings_from_freeze; "
                "it is deliberately not named or treated as FREEZE_STEP1_NAME and contains no request-side model/prompt freeze."
            ),
        },
    }


def write_preparation_package(package_dir: Path, *, revision: str = "v9") -> dict:
    """Write a new, non-overwriting offline package and prove binding recovery."""

    package_dir = Path(package_dir)
    if package_dir.exists():
        raise FileExistsError(f"拒绝覆盖既有准备包：{package_dir}")
    if revision not in {"v9", "v9.1"}:
        raise ValueError("只允许写 v9 或独立的 v9.1 准备包")
    built = build_preparation(revision=revision)
    package_dir.mkdir(parents=True, exist_ok=False)
    task_dir = package_dir / "tasks"
    task_dir.mkdir()
    binding_rows = [row["task_binding"] for row in built["task_rows"]]
    recovery_snapshot = {
        "snapshot_kind": "offline_preparation_bindings_not_formal_freeze",
        "label": PACKAGE_LABEL,
        "formal_registered": False,
        "formal_digest_obligation": built["manifest"]["formal_digest_obligation"]["status"],
        "inputs": binding_rows,
    }
    (package_dir / "离线绑定恢复快照-非正式冻结.json").write_text(
        json.dumps(recovery_snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    recovered = bindings_from_freeze(json.loads(
        (package_dir / "离线绑定恢复快照-非正式冻结.json").read_text(encoding="utf-8")
    ))
    restored_exactly = all(
        recovered[row["task_binding"]["task_id"]].as_dict() == row["task_binding"]
        for row in built["task_rows"]
    )
    if not restored_exactly:
        raise AssertionError("bindings_from_freeze 未能无损恢复离线TaskBinding")

    for row in built["task_rows"]:
        task_id = row["task_binding"]["task_id"]
        (task_dir / f"{task_id}.json").write_text(
            json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    (package_dir / "task-definitions.json").write_text(
        json.dumps([row["task_binding"]["spec"] for row in built["task_rows"]], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (package_dir / "member-source-basis.json").write_text(
        json.dumps(built["members"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (package_dir / "manifest.json").write_text(
        json.dumps({**built["manifest"], "binding_recovery_verified": True}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "package_dir": str(package_dir),
        "task_count": len(built["task_rows"]),
        "initial_normal_count": 6,
        "remaining_normal_count": 2,
        "fault_count": 2,
        "selected_members": len(built["members"]),
        "binding_recovery_verified": restored_exactly,
        "formal_registered": False,
        "formal_freeze_created": False,
        "digest_obligation": "not_implemented",
        "model_requests": 0,
        "formal_runs": 0,
    }


def load_preparation_package(package_dir: Path) -> tuple[list[dict], dict[str, TaskBinding], dict]:
    package_dir = Path(package_dir)
    manifest = json.loads((package_dir / "manifest.json").read_text(encoding="utf-8"))
    snapshot = json.loads((package_dir / "离线绑定恢复快照-非正式冻结.json").read_text(encoding="utf-8"))
    rows = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((package_dir / "tasks").glob("T*.json"))
    ]
    bindings = bindings_from_freeze(snapshot)
    return rows, bindings, manifest


def _preflight_result(task_row: dict, binding: TaskBinding) -> dict:
    manual = task_row["manual_expectation"]
    variable_order = tuple(task_row.get("reference_variable_order") or ())
    evaluation = RouteEvaluator(binding.search_input).evaluate(variable_order)
    result = evaluation.result
    full_order = tuple(binding.search_input.fixed_order) + variable_order
    if result is None:
        calc_summary = None
        conflicts = []
        error = getattr(evaluation, "error", None)
    else:
        calc_summary = {
            "fully_calculable": result.fully_calculable,
            "timeline_feasible": result.timeline_feasible,
            "future_hard_constraints_passed": result.future_hard_constraints_passed,
            "budget_passed": result.budget_passed,
            "return_only": result.return_only,
            "return_only_eligible": result.return_only_eligible,
            "planned_node_ids": list(result.planned_node_ids),
            "must_visit_satisfied_ids": list(result.must_visit_satisfied_ids),
            "must_visit_unmet_ids": list(result.must_visit_unmet_ids),
            "interest_score": result.interest_score,
            "return_sod": result.return_sod,
            "finish_sod": result.finish_sod,
            "drive_seconds": result.total_drive_seconds,
            "visit_seconds": result.total_visit_seconds,
            "rest_seconds": result.total_rest_seconds,
            "paid_total_cents": result.paid_total_cents,
            "future_due_total_cents": result.future_due_total_cents,
            "cumulative_ticket_cents": result.cumulative_ticket_cents,
            "budget_cents": result.budget_cents,
            "ticket_lines": [
                {"node_id": line.node_id, "source": line.source, "cents": line.cents}
                for line in result.ticket_lines
            ],
            "segments": [
                {
                    "kind": segment.kind,
                    "start_sod": segment.start_sod,
                    "end_sod": segment.end_sod,
                    "seconds": segment.seconds,
                    "node_id": segment.node_id,
                    "from_node_id": segment.from_node_id,
                    "to_node_id": segment.to_node_id,
                    "is_prediction": segment.is_prediction,
                }
                for segment in result.segments
            ],
        }
        conflicts = [
            {
                "code": conflict.code,
                "message": conflict.message,
                "node_id": conflict.node_id,
                "from_node_id": conflict.from_node_id,
                "to_node_id": conflict.to_node_id,
                "expected": conflict.expected,
                "actual": conflict.actual,
                "detail": conflict.detail,
            }
            for conflict in result.conflicts
        ]
        error = None

    expected_passed = bool(manual["expected_formally_passed"])
    passed_match = bool(evaluation.formally_passed) == expected_passed
    numeric_match = True
    if expected_passed and calc_summary is not None:
        for expected_key, actual_key in (
            ("expected_finish_sod", "finish_sod"),
            ("expected_drive_seconds", "drive_seconds"),
            ("expected_visit_seconds", "visit_seconds"),
            ("expected_rest_seconds", "rest_seconds"),
            ("expected_paid_cents", "paid_total_cents"),
            ("expected_future_due_cents", "future_due_total_cents"),
            ("expected_cumulative_cents", "cumulative_ticket_cents"),
        ):
            if expected_key in manual and calc_summary.get(actual_key) != manual[expected_key]:
                numeric_match = False
        if "expected_interest_score" in manual and calc_summary.get("interest_score") != manual["expected_interest_score"]:
            numeric_match = False
    if binding.task_id == "T09-initial-missing-transport":
        point = binding.fault_point
        pair = (point.get("from_node_id"), point.get("to_node_id"))
        present = any(
            (leg.from_node_id, leg.to_node_id) == pair for leg in binding.search_input.legs
        )
        required = pair[0] in binding.search_input.fixed_order and pair[1] in full_order
        passed_match = passed_match and not present and required and not bool(evaluation.formally_passed)
    if binding.task_id == "T10-initial-unknown-price":
        node = next((node for node in binding.search_input.nodes if node.node_id == "CS-REAL-32"), None)
        unknown_is_preserved = node is not None and node.ticket.status.value == "unknown" and node.ticket.cents is None
        passed_match = passed_match and unknown_is_preserved and not bool(evaluation.formally_passed)
    return {
        "task_id": binding.task_id,
        "record_kind": "unified_calculation_reference_route_precheck_not_formal_result",
        "expected_formally_passed": expected_passed,
        "actual_formally_passed": bool(evaluation.formally_passed),
        "fully_calculable": bool(evaluation.fully_calculable),
        "expectation_match": passed_match and numeric_match,
        "manual_reference_variable_order": list(variable_order),
        "full_route_order_including_fixed_prefix": list(full_order),
        "fault_injected": binding.fault_injected,
        "fault_kind": binding.fault_kind,
        "fault_point": binding.fault_point,
        "conflicts": conflicts,
        "adapter_conflicts": list(evaluation.adapter_conflicts),
        "calculation": calc_summary,
        "error": error,
    }


def run_preflight(package_dir: Path) -> dict:
    """Run one human reference route per prepared task through the unified RouteEvaluator."""

    rows, bindings, manifest = load_preparation_package(package_dir)
    results = [_preflight_result(row, bindings[row["task_binding"]["task_id"]]) for row in rows]
    failures = [row["task_id"] for row in results if not row["expectation_match"]]
    payload = {
        "label": PACKAGE_LABEL,
        "record_kind": "input_correctness_precheck_not_formal_experiment_result",
        "dataset_key": DATASET_KEY,
        "applicable_date": SOURCE_DATE,
        "task_count": len(results),
        "normal_prechecks": 8,
        "fault_prechecks": 2,
        "all_expectations_match": not failures,
        "mismatched_tasks": failures,
        "candidate_model_requests": 0,
        "ga_runs": 0,
        "formal_logical_runs_executed": 0,
        "formal_denominator_preserved": manifest["task_plan"],
        "digest_obligation": manifest["formal_digest_obligation"],
        "results": results,
    }
    path = Path(package_dir) / "unified-calculation-preflight.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def build_development_cases(snapshot: dict | None = None) -> tuple[dict[str, Any], ...]:
    """Two standalone smoke inputs, explicitly outside T01-T10 and all formal denominators."""

    if snapshot is None:
        snapshot = load_source_bundle()["compiled_snapshot"]
    park = realdata.search_input_from_snapshot(
        snapshot,
        codes=("CS-REAL-32",),
        date=SOURCE_DATE,
        depart_sod=32400,
        deadline_sod=50400,
        budget_cents=10000,
        must_visit=("CS-REAL-32",),
        interest_tags=("休闲",),
        origin_id=ORIGIN,
    )
    park["request_id"] = "v9-development:DEV-REAL-01-single-park"
    return_only_snapshot = _execution_two_places()
    returning = realdata.search_input_from_snapshot(
        snapshot,
        codes=("CS-REAL-01", "CS-REAL-08"),
        date=SOURCE_DATE,
        depart_sod=35100,
        deadline_sod=64800,
        budget_cents=30000,
        must_visit=(),
        interest_tags=(),
        origin_id=ORIGIN,
    )
    returning["mode"] = MODE_REMAINING
    returning["candidate_ids"] = []
    returning["searchable_ids"] = []
    returning["must_visit_ids"] = []
    returning["execution"] = return_only_snapshot
    returning["request_id"] = "v9-development:DEV-REAL-02-return-only"
    return (
        {
            "case_id": "DEV-REAL-01-single-park",
            "label": "development GA smoke only; not T01-T10 and not a formal result",
            "manual_reference_order": ["CS-REAL-32"],
            "input": input_from_dict(park),
            "seed": 39001,
        },
        {
            "case_id": "DEV-REAL-02-return-only",
            "label": "development GA smoke only; not T01-T10 and not a formal result",
            "manual_reference_order": [],
            "input": input_from_dict(returning),
            "seed": 39002,
        },
    )


def run_development_smoke(package_dir: Path) -> dict:
    """Run at most two explicitly separate development-only GA examples."""

    package_dir = Path(package_dir)
    if (package_dir / "development-ga-smoke.json").exists():
        raise FileExistsError("拒绝覆盖已有开发GA冒烟结果")
    params = SearchParams()
    results = []
    for case in build_development_cases():
        run = run_measured_search(case["input"], params, seed=int(case["seed"]))
        outcome = run.outcome
        best = outcome.best_evaluation
        results.append({
            "case_id": case["case_id"],
            "label": case["label"],
            "date": case["input"].date,
            "seed": case["seed"],
            "manual_reference_order": case["manual_reference_order"],
            "search_params": params.as_dict(),
            "status": "succeeded" if outcome.succeeded else "no_feasible",
            "formally_passed": bool(outcome.succeeded),
            "stop_reason": outcome.stop_reason,
            "best_order": list(outcome.best.route) if outcome.best is not None else [],
            "best_calculation_passed": bool(best and best.formally_passed),
            "counts": dict(outcome.counts),
            "duration_ms": outcome.duration_ms,
        })
    payload = {
        "label": "development GA smoke only; not formal T01-T10 results",
        "development_case_count": len(results),
        "formal_task_count_changed": False,
        "formal_denominator_changed": False,
        "candidate_model_requests": 0,
        "formal_runs_executed": 0,
        "parameters": params.as_dict(),
        "results": results,
    }
    path = package_dir / "development-ga-smoke.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=PACKAGE_LABEL)
    parser.add_argument("action", choices=("prepare", "preflight", "development-smoke"))
    parser.add_argument("--package-dir", default=None)
    parser.add_argument("--revision", choices=("v9", "v9.1"), default="v9")
    args = parser.parse_args(argv)
    package_dir = Path(args.package_dir) if args.package_dir else (
        V91_PACKAGE_DIR if args.revision == "v9.1" else DEFAULT_PACKAGE_DIR
    )
    if args.action == "prepare":
        print(json.dumps(write_preparation_package(package_dir, revision=args.revision), ensure_ascii=False, sort_keys=True))
        return 0
    if args.action == "preflight":
        report = run_preflight(package_dir)
        print(json.dumps({key: report[key] for key in (
            "record_kind", "task_count", "normal_prechecks", "fault_prechecks",
            "all_expectations_match", "mismatched_tasks", "candidate_model_requests", "ga_runs",
        )}, ensure_ascii=False, sort_keys=True))
        return 0 if report["all_expectations_match"] else 2
    report = run_development_smoke(package_dir)
    print(json.dumps({
        "label": report["label"],
        "development_case_count": report["development_case_count"],
        "candidate_model_requests": 0,
        "formal_runs_executed": 0,
        "results": report["results"],
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
