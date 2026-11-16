"""10 个合成任务的冻结定义与输入构建（纯离线：只读合成样例，不碰数据库）。

设计要点：

- 任务**只覆盖合成数据**能表达的场景：初始/剩余、正常、紧预算、紧时间、固定休息、
  预约、仅返程、缺路段与未知票价；
- 每个任务带**人工写的独立预期**（`expectation`），由规格与 T0 手算给出，不由算法输出反推；
- 输入用现有 `tripcalc` 快照类型构建，并交给现有 `routesearch.SearchInput`；
  两个实验组只差 `seed_routes`/`seed_sources`（候选夹具），其余条件、参数、初始个体完全一致。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routesearch import (  # noqa: E402
    MODE_INITIAL,
    MODE_REMAINING,
    SearchInput,
    SearchParams,
    input_to_dict,
)
from tripcalc import (  # noqa: E402
    CurrentActivity,
    ExecutionSnapshot,
    Interval,
    Money,
    Payment,
    VisitRecord,
    load_sample,
)

from . import RehearsalBoundaryError  # noqa: E402

#: 冻结的 10 个种子（人工固定，不随机生成，保证可复现）
SEEDS: tuple[int, ...] = (
    20261025,
    20261026,
    20261027,
    20261028,
    20261029,
    20261030,
    20261031,
    20261101,
    20261102,
    20261103,
)

#: 冻结的参数：工程默认值（`SearchParams` 默认），**不调参**
PARAMS = SearchParams()

#: 冻结的数据集路径（相对项目根）
DATASET_PATH = "data/synthetic/SYN-DS-T0-v1.json"
DATASET_ID = "SYN-DS-T0/1.0.0"
DATE = "2026-10-24"
ORIGIN_ID = "SYN-O0"

GROUP_RANDOM = "random"  # 随机初始化 GA
GROUP_FIXTURE = "fixture"  # 人工固定候选夹具初始化 GA（不是真实 AI）

GROUP_LABELS = {
    GROUP_RANDOM: "随机初始化 GA（无外部候选）",
    GROUP_FIXTURE: "人工固定候选夹具初始化 GA（fixture/manual，非真实 AI）",
}


@dataclass(frozen=True)
class TaskSpec:
    """一个合成任务的冻结定义。"""

    task_id: str
    title: str
    mode: str
    expectation_kind: str
    expectation: str
    searchable: tuple[str, ...]
    must_visit: tuple[str, ...] = ()
    depart_sod: int = 35100  # 09:45
    deadline_sod: int = 64800  # 18:00
    budget_cents: int = 10000  # 100.00 元
    interests: tuple[str, ...] = ("历史", "自然")
    reservations: tuple[str, ...] = ()
    rests: tuple[tuple[int, int, str], ...] = ()
    dataset_fixture: str = ""
    fixed_order: tuple[str, ...] = ()
    execution: dict | None = None

    @property
    def full_candidates(self) -> tuple[str, ...]:
        """进入统一核算的完整候选清单（含固定前缀）。"""

        seen: list[str] = []
        for code in tuple(self.fixed_order) + tuple(self.searchable):
            if code not in seen:
                seen.append(code)
        return tuple(seen)

    def spec_payload(self) -> dict:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "mode": self.mode,
            "expectation_kind": self.expectation_kind,
            "expectation": self.expectation,
            "searchable": list(self.searchable),
            "must_visit": list(self.must_visit),
            "depart_sod": self.depart_sod,
            "deadline_sod": self.deadline_sod,
            "budget_cents": self.budget_cents,
            "interests": list(self.interests),
            "reservations": list(self.reservations),
            "rests": [list(item) for item in self.rests],
            "dataset_fixture": self.dataset_fixture,
            "fixed_order": list(self.fixed_order),
            "execution": self.execution,
        }


def _execution_snapshot(payload: dict | None) -> ExecutionSnapshot | None:
    if payload is None:
        return None
    activity = payload.get("current_activity")
    return ExecutionSnapshot(
        current_sod=int(payload["current_sod"]),
        current_location_id=str(payload["current_location_id"]),
        visits=tuple(
            VisitRecord(
                str(item["node_id"]),
                item.get("arrive_sod"),
                item.get("visit_start_sod"),
                item.get("leave_sod"),
                item.get("result"),
            )
            for item in payload.get("visits", ())
        ),
        payments=tuple(
            Payment(str(item["node_id"]), Money.known(int(item["cents"])))
            for item in payload.get("payments", ())
        ),
        current_activity=None
        if activity is None
        else CurrentActivity(
            str(activity["node_id"]), int(activity["visit_start_sod"]), int(activity["estimated_leave_sod"])
        ),
        rests_done=tuple(
            Interval(int(item[0]), int(item[1]), str(item[2])) for item in payload.get("rests_done", ())
        ),
        rests_missed=tuple(
            Interval(int(item[0]), int(item[1]), str(item[2])) for item in payload.get("rests_missed", ())
        ),
        history_deviations=(),
    )


def dataset_for(spec: TaskSpec):
    """任务使用的合成数据集（基础集或已应用边界夹具的副本）。"""

    dataset = load_sample(ROOT / DATASET_PATH)
    if not spec.dataset_fixture:
        return dataset
    from tripcalc import apply_fixture

    return apply_fixture(dataset, spec.dataset_fixture)


def build_input(
    spec: TaskSpec,
    *,
    seed_routes: tuple[tuple[str, ...], ...] = (),
    seed_sources: tuple[str, ...] = (),
) -> SearchInput:
    """按冻结定义构建一次搜索输入；两个实验组只差 `seed_routes`/`seed_sources`。"""

    dataset = dataset_for(spec)
    if spec.mode not in {MODE_INITIAL, MODE_REMAINING}:
        raise RehearsalBoundaryError(f"未知任务模式：{spec.mode}")
    return SearchInput(
        mode=spec.mode,
        date=DATE,
        origin_id=ORIGIN_ID,
        depart_sod=int(spec.depart_sod),
        deadline_sod=int(spec.deadline_sod),
        budget_cents=int(spec.budget_cents),
        interest_tags=tuple(spec.interests),
        reservation_ids=tuple(spec.reservations),
        rest_intervals=tuple(Interval(int(a), int(b), str(label)) for a, b, label in spec.rests),
        nodes=tuple(dataset.nodes),
        legs=tuple(dataset.legs),
        searchable_ids=tuple(spec.searchable),
        must_visit_ids=tuple(spec.must_visit),
        candidate_ids=spec.full_candidates,
        fixed_order=tuple(spec.fixed_order),
        seed_routes=tuple(tuple(route) for route in seed_routes),
        seed_sources=tuple(seed_sources),
        execution=_execution_snapshot(spec.execution),
        dataset_note=DATASET_ID,
        request_id=f"rehearsal:{spec.task_id}",
    )


#: 10 个冻结任务（覆盖任务文件要求的场景类型）
TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        task_id="T01-initial-baseline",
        title="初始规划：五景点候选、甲必去、宽松预算",
        mode=MODE_INITIAL,
        expectation_kind="closed_loop",
        expectation="起返闭环、逐段可核对；甲必去必须出现；预算 100 元足以容纳选定子集（T0 HC-1 手算基线）。",
        searchable=("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E"),
        must_visit=("SYN-A",),
    ),
    TaskSpec(
        task_id="T02-initial-must-visit-c",
        title="初始规划：丙为必去、三景点候选",
        mode=MODE_INITIAL,
        expectation_kind="must_visit",
        expectation="丙（游览 3 小时、17:00 闭馆）必须出现在路线里且整段落在开放窗口内。",
        searchable=("SYN-A", "SYN-B", "SYN-C"),
        must_visit=("SYN-C",),
    ),
    TaskSpec(
        task_id="T03-initial-tight-budget",
        title="紧预算：候选门票合计 125 元、预算 60 元",
        mode=MODE_INITIAL,
        expectation_kind="tight_budget",
        expectation="任何正式通过方案的门票合计不得超过 60 元；全选必然超预算，属预算约束失败而非整体无解。",
        searchable=("SYN-A", "SYN-C", "SYN-E"),
        budget_cents=6000,
    ),
    TaskSpec(
        task_id="T04-initial-tight-time",
        title="紧时间：15:30 出发、17:30 返程截止",
        mode=MODE_INITIAL,
        expectation_kind="tight_time",
        expectation="两小时内只能容纳极短行程；甲需 2 小时游览且 17:30 闭馆，单独安排甲也会触碰截止，属时间约束紧张。",
        searchable=("SYN-A", "SYN-B"),
        depart_sod=55800,
        deadline_sod=63000,
    ),
    TaskSpec(
        task_id="T05-initial-rest-noon",
        title="固定休息：12:00—13:00 午休、三景点候选",
        mode=MODE_INITIAL,
        expectation_kind="rest",
        expectation="休息不得拆分完整游览，且只能落在起点或允许休息的节点；游览必须整段在开放窗口内。",
        searchable=("SYN-A", "SYN-B", "SYN-C"),
        rests=((43200, 46800, "午休"),),
    ),
    TaskSpec(
        task_id="T06-initial-reservation",
        title="预约：丁需预约且已确认、丙丁候选",
        mode=MODE_INITIAL,
        expectation_kind="reservation",
        expectation="丁的预约已确认，可参与正式通过；未确认预约时未来硬约束必须不通过（本任务取已确认分支）。",
        searchable=("SYN-C", "SYN-D"),
        reservations=("SYN-D",),
    ),
    TaskSpec(
        task_id="T07-remaining-normal",
        title="剩余规划：丙已完成并付款，当前 13:00 在丙",
        mode=MODE_REMAINING,
        expectation_kind="remaining",
        expectation="已完成的丙不再作为未来可选项（不进顺序）；累计费用=已付 45 元+将来未付入园费用；甲为必去仍未完成。",
        searchable=("SYN-A", "SYN-B", "SYN-D", "SYN-E"),
        must_visit=("SYN-A",),
        execution={
            "current_sod": 46800,
            "current_location_id": "SYN-C",
            "visits": [
                {
                    "node_id": "SYN-C",
                    "arrive_sod": 32400,
                    "visit_start_sod": 32400,
                    "leave_sod": 43200,
                    "result": "completed",
                }
            ],
            "payments": [{"node_id": "SYN-C", "cents": 4500}],
            "current_activity": None,
        },
    ),
    TaskSpec(
        task_id="T08-remaining-return-only",
        title="仅返程：全部景点已完成、无当前活动",
        mode=MODE_REMAINING,
        expectation_kind="return_only",
        expectation="没有可变候选时退化为「仅返程」：空路线即返程，仍要求累计预算通过且无未完成必去。",
        searchable=(),
        execution={
            "current_sod": 54000,
            "current_location_id": "SYN-B",
            "visits": [
                {
                    "node_id": "SYN-A",
                    "arrive_sod": 35100,
                    "visit_start_sod": 36000,
                    "leave_sod": 43200,
                    "result": "completed",
                },
                {
                    "node_id": "SYN-B",
                    "arrive_sod": 43800,
                    "visit_start_sod": 43800,
                    "leave_sod": 49200,
                    "result": "completed",
                },
            ],
            "payments": [{"node_id": "SYN-A", "cents": 3000}],
            "current_activity": None,
        },
    ),
    TaskSpec(
        task_id="T09-initial-missing-transport",
        title="资料缺失：移除 SYN-C → SYN-A 路段，且顺序被固定为 丙→甲",
        mode=MODE_INITIAL,
        expectation_kind="missing_catalog",
        expectation="顺序固定为 丙→甲 时必然需要被移除的 SYN-C → SYN-A 路段；缺路段不能用 0 秒或直线距离代替，必须判为不可完整核算。",
        searchable=("SYN-A",),
        must_visit=("SYN-A", "SYN-C"),
        fixed_order=("SYN-C",),
        dataset_fixture="FIX-MISSING-REVERSE-TRANSPORT",
    ),
    TaskSpec(
        task_id="T10-initial-unknown-price",
        title="未知票价：丁戊都是必去，丁票价状态 unknown",
        mode=MODE_INITIAL,
        expectation_kind="unknown_price",
        expectation="丁与戊都必须选中，因此任何路线都含丁；丁金额未知不得按 0 计入，门票合计与预算检查必须判为资料缺失。",
        searchable=("SYN-D", "SYN-E"),
        must_visit=("SYN-D", "SYN-E"),
        reservations=("SYN-D",),
        dataset_fixture="FIX-UNKNOWN-TICKET-PRICE",
    ),
)


def task_by_id(task_id: str) -> TaskSpec:
    for spec in TASKS:
        if spec.task_id == task_id:
            return spec
    raise RehearsalBoundaryError(f"未知任务：{task_id}")


def frozen_inputs() -> dict[str, dict]:
    """每个任务的基础输入（无外部候选）序列化结果，用于冻结与比对。"""

    return {spec.task_id: input_to_dict(build_input(spec)) for spec in TASKS}


__all__ = [
    "DATASET_ID",
    "DATASET_PATH",
    "DATE",
    "GROUP_FIXTURE",
    "GROUP_LABELS",
    "GROUP_RANDOM",
    "ORIGIN_ID",
    "PARAMS",
    "SEEDS",
    "TASKS",
    "TaskSpec",
    "build_input",
    "dataset_for",
    "frozen_inputs",
    "task_by_id",
]
