"""实验执行链：合成离线自检与真实资料正式批次共用既有消费者。

- ``formal-selfcheck`` 保留合成输入/本地脚本替身，输出标注非正式结果；
- ``formal register`` 从审核后的 v9.1 TaskBinding 写入请求前冻结，不构造 provider、不读 Key、不占预算；
- ``formal inspect`` 直比完整副本并只读查看，不加载模型配置；
- 只有显式 ``formal run/resume --provider real`` 且存在未保存任务候选时，才构造既有
  ``RealAdapterProvider`` 并使用共享 ``AiBudget/AiLedger``；候选按任务保存供10个种子复用；
- 正式批次冻结按 2026-11-02 冻结方式修订 v2：完整源码/资料/输入副本 + 直接内容比较，不计算 SHA/摘要；
- GA、统一核算、候选验证、费用预算、统计与恢复都复用原有消费者，本模块不另写一套。

第 37 轮修正（对照代码审阅 9 项）
--------------------------------

1. **反馈真正送达模型**：下一轮 messages 由「冻结的提示模板 + 任务实际输入 + 上一轮原始回答 + 具体失败」
   组成（`build_messages` + 候选上下文）；失败才反馈、通过即停；provider 异常也占一次尝试并保留错误。
2. **第一步冻结实际输入**：每任务保存完整 `input_to_dict(search_input)`、任务定义与**故障具体注入点**；
   候选评价与 GA 都从该快照运行，不再在运行时重读可变样例。
3. **统计不乘 10**：候选尝试数与 usage 从**第二步持久化记录**按候选批次去重统计，不从 10 个种子的 GA 行加总。
4. **可用续跑**：`resume` 复用已持久化候选，终态跳过、异常/中断重试并递增 attempt。
5. **非法顺序不冒充已注入**：只注入合法候选或可解释的修复种子；合法但核算失败可作种子，但不算 AI 通过。
6. **计时语义**：`search_ms` 来自搜索；`replay_ms` 未执行独立重放 → `null` + 原因；
   首次端到端按**任务**从候选请求开始到首个 GA 结果结束。
7. **分类与报告**：按既有评价的 `fully_calculable`/冲突字段细分失败类别；分层、按任务配对与质量都给全。
8. **夹具**：默认响应脚本改用**已知手写路线**（`experiments.fixtures`），不在运行时用待测核算器挑路线。
9. 文档同步见 README / 正式待办 / 回执。
"""

from __future__ import annotations

import csv
import importlib.metadata
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from aiadapter.redact import redact

from . import FORMAL_MODE_READY, RehearsalBoundaryError
from . import fixtures as fixture_defs
from . import runner as runner_module
from . import tasks as task_defs

#: 本模块产出的统一标注
SELF_CHECK_LABEL = "离线流程自检，非正式论文结果"
FORMAL_LABEL = "正式实验（尚未启动）"

#: 自检证据目录（**独立新目录**，不覆盖旧演练证据）
SELF_CHECK_ROOT = runner_module.ROOT / "docs/实施/证据/T6-正式流程自检"
REALDATA_FORMAL_ROOT = runner_module.ROOT / "docs/实施/证据/T6-真实资料正式实验"
SOURCE_SNAPSHOT_NAME = "冻结副本"
SOURCE_SNAPSHOT_MANIFEST = "冻结副本/文件清单与直比.json"
STEP1_COPY_NAME = "冻结副本/第一步冻结-注册副本.json"

FORMAL_REAL_LABEL = "真实资料正式实验"
FORMAL_TEST_LABEL = "隔离正式入口链路测试（非正式结果）"
FORMAL_GROUP_LABELS = {
    task_defs.GROUP_RANDOM: "纯GA随机初始化（A组）",
    task_defs.GROUP_FIXTURE: "模型候选初始化（B组）",
}

FREEZE_STEP1_NAME = "冻结-第一步-请求前.json"
FREEZE_STEP2_NAME = "冻结-第二步-调用后追加.jsonl"
CANDIDATE_BATCH_NAME = "候选批次.json"
RUNS_NAME = "逐条运行.jsonl"
CSV_NAME = "逐条运行.csv"
SUMMARY_NAME = "汇总.json"
REPORT_NAME = "流程自检报告.md"
FORMAL_REPORT_NAME = "正式实验报告.md"
PIPELINE_TEST_REPORT_NAME = "正式入口隔离测试报告.md"

#: 退化原因
DEGRADE_BUDGET = "budget_exhausted"
DEGRADE_NO_PROVIDER = "no_provider"
DEGRADE_PROVIDER_ERROR = "provider_error"
DEGRADE_CANDIDATE_REJECTED = "candidate_rejected"
#: 本地预算/配置阻断：**没有发出任何请求**，不能计成已发出的调用
DEGRADE_CONFIG_BLOCKED = "config_blocked"
DEGRADE_SCRIPT_EXHAUSTED = "script_exhausted"

#: 注入种类
INJECT_PASSED = "passed_candidate"
INJECT_LEGAL_UNPASSED = "legal_candidate_calc_failed"
INJECT_DERIVED = "derived_seed"
INJECT_EMPTY_LEGAL = "legal_empty_route"
INJECT_NONE = "no_legal_candidate"

#: 记录类型
KIND_START = "start"
KIND_COMPLETE = "complete"
KIND_FAILED = "failed"
KINDS = (KIND_START, KIND_COMPLETE, KIND_FAILED)

#: 候选评价：首份 + 最多两次反馈；候选阶段名（提供者与冻结都用它）
MAX_FEEDBACK_ROUNDS = 2
CANDIDATE_STAGE = "candidate"

#: 运行状态
STATUS_SUCCEEDED = "succeeded"
STATUS_NO_FEASIBLE = "no_feasible"
STATUS_FAILED = "failed"

#: 记录 schema（本模块自己的版本，与旧演练的记录分开）
RECORD_SCHEMA = 2

#: 未执行独立重放的说明（不把序列化时间写成重放）
REPLAY_NOT_MEASURED = "未执行独立重放：本轮没有独立重放步骤，重放耗时不适用（不把序列化时间写成重放）"


class FormalDependencyError(RehearsalBoundaryError):
    """正式流程的依赖或边界问题（继承既有边界异常，便于统一处理）。"""


class ProviderBlocked(FormalDependencyError):
    """**请求发出之前**的本地阻断（预算/配置/脚本用尽）。

    与「已发出但失败」严格区分：这类阻断**不计**候选尝试、**不写**「调用后」记录，
    只作为 `not_requested` 原因单独记。
    """


# --------------------------------------------------------------------------- #
# 依赖清单（`python -m experiments formal` 的拒绝依据）
# --------------------------------------------------------------------------- #

FORMAL_DEPENDENCIES: tuple[dict, ...] = (
    {
        "item": "真实资料来源与日期适用范围",
        "status": "v8 已验收 20 个 2026-10-31 可核算场馆；v9 离线任务绑定已准备",
        "note": (
            "来源为 REAL-DS-CS/2026-10-31.7.1-review，源数据集仍 planning_ready=false；"
            "正式候选只使用逐项审定的 20 个不同场馆与预设起点。29 自驾排除、31 重复身份不进入任务；"
            "其他缺项仍待核实。该日期快照不可改 date 复用于其他日期。v9 准备包尚未作为正式批次注册/冻结。"
        ),
        "ready": True,
    },
    {
        "item": "真实有向交通矩阵",
        "status": "v7.1/v8 已验收的 OSM / 本地 OSRM 静态矩阵",
        "note": (
            "沿用 2026-10-28 OSRM 生成并在 v8 独立核验的有向矩阵；本批不重采、不调用高德路由。"
            "矩阵仅供静态时间估计，不含实时交通或停车/下客入口认证。"
        ),
        "ready": True,
    },
    {
        "item": "当前静态路网来源与归因",
        "status": "既有 OSM / OSRM 来源及 ODbL 归因已记录",
        "note": (
            "v7.1 输入记录 OpenStreetMap ODbL-1.0 与署名；地图 SDK 仅用于用户手动在线显示，"
            "不作为交通矩阵来源。本项只覆盖现有本地学术任务输入，不授权新增采集或省略对外发布署名。"
        ),
        "ready": True,
    },
    {
        "item": "真实模型候选请求与正式记账",
        "status": "正式执行入口复用 RealAdapterProvider 与共享账本；本轮只做隔离 Mock 验证",
        "note": (
            "只有显式 formal run/resume 且仍有未保存的任务候选时才读取服务端配置并构造 provider；"
            "预算仍走既有共享账本。本轮没有真实模型请求或费用，当前模型与价格须由编排在真实请求前核对。"
        ),
        "ready": True,
    },
    {
        "item": "正式批次注册与实际请求",
        "status": "v10 入口已实现；本轮未注册 live 批次、未发出请求",
        "note": (
            "正式注册命令要求显式 v9.1 真实准备包、请求模型标识与生成参数；register/inspect 不读取 Key。"
            "本轮只在临时测试目录验证链路；编排仍须核对实际模型/价格并决定何时注册与运行。"
        ),
        "ready": False,
    },
    {
        "item": "冻结完整副本与内容直比",
        "status": "按冻结方式修订 v2 实现，不使用摘要算法",
        "note": (
            "第一步冻结包含完整 TaskBinding/SearchInput；运行与续跑逐文件比较当前运行源码及源资料与批次副本，"
            "并比较注册输入副本。该方法依据 2026-11-02 冻结方式修订 v2，明确替代早期待办额外提出的 SHA/摘要方法。"
            "v9 历史 digest_obligation=not_implemented 保留原样；本方法不声称 SHA 已实现。"
        ),
        "ready": True,
    },
)


def dependency_rows() -> list[dict]:
    return [dict(row) for row in FORMAL_DEPENDENCIES]


def blockers() -> list[str]:
    return [row["item"] for row in FORMAL_DEPENDENCIES if not row.get("ready")]


def formal_entry(*_args, **_kwargs) -> None:
    """无参数入口保持拒绝，并给出显式操作选项；不隐式构造 provider 或读取 Key。"""

    raise FormalDependencyError(
        "正式实验模式未就绪/未执行：请明确选择 formal register、formal inspect、formal run 或 formal resume。"
        "register/inspect 不读取 Key、不占预算；只有显式 run/resume 且存在未保存候选时才构造真实适配。"
    )


# --------------------------------------------------------------------------- #
# 1. 显式输入绑定（含**实际输入快照**）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class InputBinding:
    """输入/场景来源的**显式声明**：谁提供、可不可规划、快照怎么来的。"""

    kind: str  # "synthetic" | "real"
    dataset_id: str
    dataset_path: str
    source_declaration: str
    planning_allowed: bool
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "dataset_id": self.dataset_id,
            "dataset_path": self.dataset_path,
            "source_declaration": self.source_declaration,
            "planning_allowed": self.planning_allowed,
            "note": self.note,
        }


@dataclass(frozen=True)
class TaskBinding:
    """任务 + 输入绑定 + **实际输入快照** + 故障点声明。

    `spec_def` 是**本批冻结的任务定义**：新建批次时固定当时的 `TaskSpec`，续跑时从第一步冻结里恢复，
    因此标题/模式/期望等元数据都来自冻结定义，**不再查询当前 `task_defs.TASKS`**。
    """

    task_id: str
    stratum: str  # "initial_normal" | "remaining_normal" | "fault"
    binding: InputBinding
    search_input: Any  # SearchInput（本任务的冻结输入）
    fault_injected: bool = False
    fault_kind: str = ""
    fault_note: str = ""
    fault_point: dict = field(default_factory=dict)
    spec_def: Any = None  # 本批冻结的 TaskSpec

    @property
    def spec(self):
        """本批冻结的任务定义（有冻结定义就绝不回查当前任务表）。"""

        if self.spec_def is not None:
            return self.spec_def
        return task_defs.task_by_id(self.task_id)

    def as_dict(self) -> dict:
        from routesearch import input_to_dict

        return {
            "task_id": self.task_id,
            "stratum": self.stratum,
            "input_binding": self.binding.as_dict(),
            "fault_injected": self.fault_injected,
            "fault_kind": self.fault_kind,
            "fault_note": self.fault_note,
            "fault_point": dict(self.fault_point),
            "title": self.spec.title,
            "mode": self.spec.mode,
            "expectation_kind": self.spec.expectation_kind,
            "spec": self.spec.spec_payload(),
            "input_snapshot": input_to_dict(self.search_input),
        }


def synthetic_binding(*, note: str = "") -> InputBinding:
    return InputBinding(
        kind="synthetic",
        dataset_id=task_defs.DATASET_ID,
        dataset_path=task_defs.DATASET_PATH,
        source_declaration="synthetic-local-fixture",
        planning_allowed=False,
        note=note or "合成样例：仅用于离线流程自检，不可用于真实规划",
    )


#: 故障点声明（人工注入，与「真实资料缺失」分开标注）；`fault_point` 是**具体注入点**
FAULT_DECLARATIONS: dict[str, dict] = {
    "T09-initial-missing-transport": {
        "fault_kind": "artificial_removed_directed_leg",
        "fault_note": "人工移除某条有向路段以模拟缺交通；**不是**原始真实资料缺失",
        "fault_point": {"kind": "removed_directed_leg", "from": "SYN-C", "to": "SYN-A"},
    },
    "T10-initial-unknown-price": {
        "fault_kind": "artificial_unknown_ticket_price",
        "fault_note": "人工把某景点票价置为 unknown 以模拟未知金额；**不是**原始真实资料缺失",
        "fault_point": {"kind": "unknown_ticket_price", "node": "SYN-D"},
    },
}


def task_spec_from_payload(payload: dict):
    """从冻结的 `spec_payload()` 恢复 `TaskSpec`（复用既有序列化，不建新注册表）。"""

    from .tasks import TaskSpec

    data = dict(payload)
    for key in ("searchable", "must_visit", "interests", "reservations", "fixed_order"):
        data[key] = tuple(data.get(key) or ())
    data["rests"] = tuple(tuple(item) for item in (data.get("rests") or ()))
    return TaskSpec(**data)


def task_bindings(*, input_overrides: dict[str, Any] | None = None) -> tuple[TaskBinding, ...]:
    """10 个任务的绑定：**在这里一次性构建实际输入快照**（默认用现有合成资料）。

    `input_overrides` 允许调用方（测试或未来的真实绑定）替换某个任务的 `SearchInput`；
    绑定完成后，候选评价与 GA 都只用这份快照，不再重读可变样例。
    """

    overrides = input_overrides or {}
    rows: list[TaskBinding] = []
    for spec in task_defs.TASKS:
        fault = FAULT_DECLARATIONS.get(spec.task_id)
        stratum = (
            "fault"
            if fault
            else ("remaining_normal" if spec.mode == "remaining" else "initial_normal")
        )
        search_input = overrides.get(spec.task_id) or task_defs.build_input(spec)
        rows.append(
            TaskBinding(
                task_id=spec.task_id,
                stratum=stratum,
                binding=synthetic_binding(),
                search_input=search_input,
                fault_injected=bool(fault),
                fault_kind=(fault or {}).get("fault_kind", ""),
                fault_note=(fault or {}).get("fault_note", ""),
                fault_point=dict((fault or {}).get("fault_point") or {}),
                spec_def=spec,  # 新建批次固定**当时**的任务定义
            )
        )
    return tuple(rows)


def binding_by_id(*, input_overrides: dict[str, Any] | None = None) -> dict[str, TaskBinding]:
    return {row.task_id: row for row in task_bindings(input_overrides=input_overrides)}


def bindings_from_freeze(step1: dict) -> dict[str, TaskBinding]:
    """**续跑专用**：从第一步冻结里恢复任务绑定与输入快照（不重读可变样例）。"""

    from routesearch import input_from_dict

    rows: dict[str, TaskBinding] = {}
    for row in step1["inputs"]:
        binding = row["input_binding"]
        rows[row["task_id"]] = TaskBinding(
            task_id=row["task_id"],
            stratum=row["stratum"],
            binding=InputBinding(**binding),
            search_input=input_from_dict(row["input_snapshot"]),
            fault_injected=bool(row["fault_injected"]),
            fault_kind=row["fault_kind"],
            fault_note=row["fault_note"],
            fault_point=dict(row.get("fault_point") or {}),
            spec_def=task_spec_from_payload(row["spec"]),  # 恢复本批冻结任务定义
        )
    return rows


# --------------------------------------------------------------------------- #
# 1a. 正式批次使用的明确源码/资料副本与直接内容比较（冻结方式修订 v2）
# --------------------------------------------------------------------------- #

def _formal_snapshot_specs(preparation_dir: Path) -> list[tuple[str, Path, str]]:
    """返回本执行链实际使用的源码和资料文件；明确列举模块范围，不遍历整个工作区。"""

    project_root = Path(__file__).resolve().parent.parent
    specs: list[tuple[str, Path, str]] = []

    for package in ("routesearch", "tripcalc", "aiadapter"):
        base = project_root / package
        if not base.is_dir():
            raise FormalDependencyError(f"正式冻结所需源码目录缺失：{package}")
        for source in sorted(base.rglob("*.py")):
            if "__pycache__" in source.parts:
                continue
            rel = source.relative_to(project_root).as_posix()
            specs.append((f"runtime:{rel}", source, f"{SOURCE_SNAPSHOT_NAME}/source/{rel}"))

    project_files = (
        "experiments/__init__.py",
        "experiments/__main__.py",
        "experiments/formal.py",
        "experiments/fixtures.py",
        "experiments/freeze.py",
        "experiments/index.py",
        "experiments/realdata.py",
        "experiments/realdata_taskprep_v9.py",
        "experiments/runner.py",
        "experiments/tasks.py",
        "planning/__init__.py",
        "planning/ai_budget.py",
        "planning/ai_services.py",
        "planning/calc_adapter.py",
        "planning/errors.py",
        "planning/idempotency.py",
        "planning/models.py",
        "planning/request_log.py",
        "planning/search_services.py",
        "planning/services.py",
        "catalog/__init__.py",
        "catalog/maintenance.py",
        "catalog/models.py",
        "catalog/presentation.py",
        "catalog/rules.py",
        "accounts/models.py",
        "execution/models.py",
        "sharing/models.py",
    )
    for rel in project_files:
        source = project_root / rel
        specs.append((f"runtime:{rel}", source, f"{SOURCE_SNAPSHOT_NAME}/source/{rel}"))

    from . import realdata_taskprep_v9

    docs_root = Path(realdata_taskprep_v9.DOCS_ROOT)
    docs = (
        ("docs:system-spec", docs_root.parents[1] / "系统设计规格.md", "docs/系统设计规格.md"),
        ("docs:formal-plan-v1", docs_root / "正式实验方案-v1.md", "docs/正式实验方案-v1.md"),
        (
            "docs:freeze-method-v2",
            docs_root / "正式实验冻结方式修订-v2-20261102.md",
            "docs/正式实验冻结方式修订-v2-20261102.md",
        ),
        ("docs:real-task-guide-v9.1", docs_root / "真实任务说明-v9.1.md", "docs/真实任务说明-v9.1.md"),
    )
    for key, source, rel in docs:
        specs.append((key, source, f"{SOURCE_SNAPSHOT_NAME}/{rel}"))

    for key, source in sorted(realdata_taskprep_v9.SOURCE_FILES.items()):
        specs.append((f"source-data:{key}", Path(source), f"{SOURCE_SNAPSHOT_NAME}/data/{Path(source).name}"))

    package_files = sorted(path for path in Path(preparation_dir).rglob("*") if path.is_file())
    expected_top = {
        "manifest.json",
        "task-definitions.json",
        "member-source-basis.json",
        "离线绑定恢复快照-非正式冻结.json",
        "unified-calculation-preflight.json",
    }
    actual_top = {path.name for path in package_files if path.parent == Path(preparation_dir)}
    if actual_top != expected_top:
        raise FormalDependencyError(
            "v9.1 准备包文件不符合已审范围："
            f"缺少 {sorted(expected_top - actual_top)}，多出 {sorted(actual_top - expected_top)}。"
        )
    task_files = [path for path in package_files if path.parent.name == "tasks" and path.suffix == ".json"]
    if len(task_files) != 10 or any(path.parent != Path(preparation_dir) / "tasks" for path in task_files):
        raise FormalDependencyError("v9.1 准备包必须只含 10 份 tasks/T*.json 输入快照。")
    if len(package_files) != len(expected_top) + len(task_files):
        raise FormalDependencyError("v9.1 准备包存在未列入冻结范围的额外文件。")
    for source in package_files:
        rel = source.relative_to(preparation_dir).as_posix()
        specs.append((f"prepared-input:{rel}", source, f"{SOURCE_SNAPSHOT_NAME}/preparation/{rel}"))

    paths = [source for _, source, _ in specs]
    if len(paths) != len(set(path.resolve() for path in paths)):
        raise FormalDependencyError("冻结源码/资料清单包含重复源路径。")
    return specs


def _excluded_snapshot_path(path: Path) -> bool:
    parts = {part.casefold() for part in path.parts}
    return (
        any(part in {".venv", "venv", "node_modules", "secrets"} for part in parts)
        or path.name.casefold().startswith(".env")
        or path.suffix.casefold() in {".sqlite3", ".db", ".pbf"}
    )


def _copy_formal_snapshot(batch_dir: Path, preparation_dir: Path) -> dict:
    entries = []
    for key, source, copy_rel in _formal_snapshot_specs(preparation_dir):
        if _excluded_snapshot_path(source):
            raise FormalDependencyError(f"冻结清单意外命中禁止复制的文件：{source.name}")
        if not source.is_file():
            raise FormalDependencyError(f"正式冻结所需源码/资料文件缺失：{key}")
        destination = batch_dir / copy_rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        source_bytes = source.read_bytes()
        frozen_bytes = destination.read_bytes()
        if source_bytes != frozen_bytes:
            raise FormalDependencyError(f"首次直接内容比较失败：{key}")
        entries.append(
            {
                "key": key,
                "source_path": str(source.resolve()),
                "copy_path": copy_rel.replace("\\", "/"),
                "byte_length": len(source_bytes),
                "identical_at_registration": True,
            }
        )
    return {
        "method": "full_snapshot_direct_comparison",
        "method_revision": "正式实验冻结方式修订-v2-20261102",
        "digest_or_hash_used": False,
        "preparation_source_path": str(Path(preparation_dir).resolve()),
        "file_count": len(entries),
        "files": entries,
        "exclusions": [
            "secret/config credential files and .env",
            "environment-specific Django settings",
            "main/test databases and user records",
            "virtual environments and node_modules",
            "PBF files and OSRM mmap/routing artifacts",
        ],
        "note": "只复制本正式消费者列出的源码、v9.1任务包、已引用原始资料和规则文档；不复制整个工作区。",
    }


def _write_registered_step1_copy(batch_dir: Path) -> None:
    copy_path = batch_dir / STEP1_COPY_NAME
    copy_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with copy_path.open("xb") as handle:
            handle.write((batch_dir / FREEZE_STEP1_NAME).read_bytes())
    except FileExistsError:
        raise FormalDependencyError("第一步冻结副本已存在，拒绝覆盖注册证据。") from None


def verify_formal_snapshot(batch_dir: Path) -> dict:
    """请求或续跑前逐文件直比源码/资料副本，并核对完整 TaskBinding 输入。"""

    batch_dir = Path(batch_dir)
    step1_path = batch_dir / FREEZE_STEP1_NAME
    step1_copy = batch_dir / STEP1_COPY_NAME
    if not step1_path.is_file() or not step1_copy.is_file():
        raise FormalDependencyError("缺少正式第一步冻结或其注册副本，拒绝执行/续跑。")
    if step1_path.read_bytes() != step1_copy.read_bytes():
        raise FormalDependencyError("第一步请求前冻结与注册副本内容不同，拒绝执行/续跑。")

    step1 = read_step1(batch_dir)
    manifest_path = batch_dir / SOURCE_SNAPSHOT_MANIFEST
    if not manifest_path.is_file():
        raise FormalDependencyError("缺少完整源码/资料直接比较清单，拒绝执行/续跑。")
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    if manifest != step1.get("source_snapshot"):
        raise FormalDependencyError("正式冻结中的源码/资料清单与独立副本不同，拒绝执行/续跑。")
    if manifest.get("method") != "full_snapshot_direct_comparison" or manifest.get("digest_or_hash_used") is not False:
        raise FormalDependencyError("冻结方法与修订 v2 不符，拒绝执行/续跑。")

    preparation_dir = Path(manifest["preparation_source_path"])
    current_specs = _formal_snapshot_specs(preparation_dir)
    current = {key: (source, copy_rel) for key, source, copy_rel in current_specs}
    frozen = {row["key"]: row for row in manifest.get("files", ())}
    if set(current) != set(frozen):
        raise FormalDependencyError("当前源码/资料文件清单与注册冻结范围不同，拒绝执行/续跑。")
    for key, (source, copy_rel) in current.items():
        row = frozen[key]
        if str(source.resolve()) != row.get("source_path") or copy_rel.replace("\\", "/") != row.get("copy_path"):
            raise FormalDependencyError(f"正式冻结文件位置已变化：{key}，拒绝执行/续跑。")
        frozen_path = batch_dir / row["copy_path"]
        if not source.is_file() or not frozen_path.is_file():
            raise FormalDependencyError(f"正式冻结源码/资料缺失：{key}，拒绝执行/续跑。")
        if source.read_bytes() != frozen_path.read_bytes():
            raise FormalDependencyError(f"源码/资料与请求前冻结副本内容不同：{key}，拒绝执行/续跑。")

    prep_copy = batch_dir / SOURCE_SNAPSHOT_NAME / "preparation" / "离线绑定恢复快照-非正式冻结.json"
    prep_bindings = json.loads(prep_copy.read_text(encoding="utf8"))
    expected = dict(step1)
    expected["inputs"] = prep_bindings["inputs"]
    input_comparison = compare_step1(batch_dir, expected)
    if not input_comparison["identical"]:
        raise FormalDependencyError(
            "请求前冻结的任务输入与 v9.1 TaskBinding 直接比较不一致："
            f"{input_comparison['different_keys']}。拒绝执行/续跑。"
        )
    return {
        "method": manifest["method"],
        "files_compared": len(frozen),
        "all_files_identical": True,
        "task_inputs_identical": True,
    }


def _existing_environment_versions() -> dict:
    packages = ("Django", "httpx", "pydantic", "python-dateutil")
    versions = {}
    for package in packages:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return {"python": sys.version.split()[0], "packages_already_installed": versions}


# --------------------------------------------------------------------------- #
# 2. 两步冻结（第一步独占创建不可覆盖；第二步只追加）
# --------------------------------------------------------------------------- #


def _write_exclusive(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except FileExistsError:
        raise FormalDependencyError(
            f"冻结文件已存在，拒绝覆盖：{path.name}；重复冻结请换新的批次目录。"
        ) from None


def new_batch_id(prefix: str = "formal-selfcheck") -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:6]}"


def create_freeze(
    batch_dir: Path,
    *,
    batch_id: str,
    prompt_stage: str,
    request_model: str,
    generation_params: dict,
    provider_kind: str,
    bindings: Sequence[TaskBinding] | None = None,
    extra_rules: dict | None = None,
    experiment_kind: str = "offline_selfcheck",
    experiment_label: str = SELF_CHECK_LABEL,
    group_labels: dict[str, str] | None = None,
    group_definitions: dict[str, dict] | None = None,
    source_snapshot: dict | None = None,
    environment: dict | None = None,
    request_policy: dict | None = None,
) -> dict:
    """**第一步冻结**：把规则/输入快照/任务定义/参数/种子/提示模板/请求 model 与生成参数固定下来。

    每任务保存：输入绑定声明、**完整 `input_to_dict` 快照**、任务定义（`spec_payload`）、
    故障标记与**具体注入点**。第一步用**独占创建**写入，已存在即拒绝。
    """

    from aiadapter.prompts import PROMPT_VERSION, SYSTEM_PROMPTS, build_messages

    rows = list(bindings or task_bindings())
    # 冻结**实际使用**的提示内容（不是只记版本号）：系统提示 + 用户模板，两者都持久化
    frozen_messages = build_messages(prompt_stage, user_text="<候选请求占位>")
    selected_group_labels = dict(group_labels or task_defs.GROUP_LABELS)
    system_prompt = next(
        (item["content"] for item in frozen_messages if item.get("role") == "system"), ""
    )
    user_template = next(
        (item["content"] for item in frozen_messages if item.get("role") == "user"),
        "请给出候选景点顺序（JSON：order 数组）。",
    )
    payload = {
        "step": 1,
        "step_label": "请求前冻结（我方请求侧）",
        "label": experiment_label,
        "experiment": {
            "kind": experiment_kind,
            "label": experiment_label,
        },
        "batch_id": batch_id,
        "created_at": _now(),
        "freeze_method": (
            {
                "method": "full_snapshot_direct_comparison",
                "revision": "正式实验冻结方式修订-v2-20261102",
                "note": "以完整源码/资料/输入副本及逐文件直接内容比较固定批次；不使用摘要算法。",
            }
            if source_snapshot is not None
            else None
        ),
        "digest_obligation": (
            {
                "status": "superseded_by_v2_method",
                "note": "冻结方式修订 v2 已以完整副本和直接内容比较替代早期待办新增的 SHA/摘要方法；不声称 SHA 已实现。",
            }
            if source_snapshot is not None
            else {
                "status": "not_implemented",
                "note": (
                    "本离线自检不计算任何哈希/摘要；此历史自检记录不满足正式冻结。"
                ),
            }
        ),
        "source_snapshot": source_snapshot,
        "environment": dict(environment or {}),
        "request_policy": dict(request_policy or {}),
        "rules": {
            "planned_logical_runs": 200,
            "main_control_runs": 160,
            "diagnostic_runs": 40,
            "groups": {
                task_defs.GROUP_RANDOM: selected_group_labels[task_defs.GROUP_RANDOM],
                task_defs.GROUP_FIXTURE: selected_group_labels[task_defs.GROUP_FIXTURE],
            },
            "group_definitions": dict(group_definitions or {}),
            "pairing": "两组共享任务/数据/参数/评价预算/配对随机流；只有 B 组注入该批候选，A 组不注入",
            "quality_order": [
                {"key": "interest_score", "direction": "max"},
                {"key": "planned_count", "direction": "max"},
                {"key": "drive_seconds", "direction": "min"},
            ],
            "candidate_policy": "每任务一批候选；首份失败最多反馈 2 次；通过即停；任务内 10 种子复用该批",
            "keep_everything": ["未执行", "中断", "异常", "正常失败", "时间上限触发"],
            "rerun_policy": "异常/中断允许重试且保留旧 attempt；正常失败与终态超时不重跑",
            "budget_stop_rule": "预算触顶只停止新增模型请求：A 组继续，B 组按无 AI 退化并如实标注",
            "timing_policy": {
                "model_generation": "每任务候选请求批次单独计时，不乘以 10 个 GA 种子",
                "candidate_calculation": "候选核算按任务批次记录",
                "search": "GA 搜索按每个逻辑运行记录，含既定时间上限和停止原因",
                "replay": "未执行的独立重放保持 null 并记录原因",
                "end_to_end": "从该任务候选请求到同进程首个 GA 结果；跨进程不推算",
            },
            "cost_policy": {
                "budget_source": "系统既有共享 AiBudget/AiLedger",
                "system_budget_micros": 10000000,
                "new_budget_added": False,
                "reservation_and_usage": "复用 RealAdapterProvider 与既有 ai_budget 原子预留/结算",
                "seed_reuse": "一个任务候选批次供 10 个种子复用，费用不乘 10",
                "supplier_actual_charge": None,
                "unknown_cost": None,
            },
            "no_solution_wording": "不得从有限搜索宣称全局无解；只写「预算内未发现可行解」并列出具体核算冲突",
            **(extra_rules or {}),
        },
        "inputs": [row.as_dict() for row in rows],
        "seeds": list(task_defs.SEEDS),
        "params": task_defs.PARAMS.as_dict(),
        "algorithm_version": _algorithm_version(),
        "prompt": {
            "stage": prompt_stage,
            "prompt_version": PROMPT_VERSION,
            # 冻结**实际内容**：请求时直接使用，不再重新调用当前模板
            "system_prompt": system_prompt,
            "user_template": user_template,
            "system_prompt_from_registry": SYSTEM_PROMPTS.get(prompt_stage, ""),
            "request_preview": frozen_messages,
        },
        "model_request": {
            "requested_model": request_model,
            "generation_params": dict(generation_params),
            "provider_kind": provider_kind,
        },
    }
    _write_exclusive(batch_dir / FREEZE_STEP1_NAME, payload)
    return payload


def read_step1(batch_dir: Path) -> dict:
    path = batch_dir / FREEZE_STEP1_NAME
    if not path.exists():
        raise FormalDependencyError(f"缺少第一步冻结文件：{path}")
    return json.loads(path.read_text(encoding="utf8"))


def append_after_call(
    batch_dir: Path,
    *,
    task_id: str,
    stage: str,
    attempt: int,
    raw_text: str,
    requested_model: str,
    served_model: str | None,
    usage: dict | None,
    candidate_batch_ref: str,
    accepted: bool,
    failure_category: str = "",
    status: str = "",
    error: str = "",
    detail: dict | None = None,
    cost: dict | None = None,
    source: str = "",
    record_label: str = SELF_CHECK_LABEL,
) -> dict:
    """**第二步追加**：只往 JSONL 追加原始响应/返回 model/usage/候选批次引用；绝不改写第一步。

    `detail` 放提供者侧可回查细节（finish_reason、价格版本、预留/结算、**完整脱敏响应正文**、未知原因）；
    `source` 记**实际传输来源**（`mock`/`live`/空表示未发出）；**不得**包含 Key/Authorization 等凭据。
    `cost` 用于覆盖费用三分字段（默认全 `null`）。
    """

    step1 = read_step1(batch_dir)
    if step1["batch_id"] != batch_dir.name:
        raise FormalDependencyError("批次目录与第一步冻结里的 batch_id 不一致，拒绝追加。")

    entry = {
        "step": 2,
        "step_label": "调用返回后追加（服务返回侧）",
        "label": record_label,
        "batch_id": step1["batch_id"],
        "recorded_at": _now(),
        "task_id": task_id,
        "stage": stage,
        "attempt": int(attempt),
        "source": source,
        "raw_text": raw_text,
        "requested_model": requested_model,
        "served_model": served_model,
        "usage": usage,
        "cost": {
            "local_reservation_micros": None,
            "estimated_by_frozen_price_micros": None,
            "actual_verifiable_micros": None,
            "note": "本地记账/估算/实际扣费三者分开；未知一律 null，不填 0",
            **(cost or {}),
        },
        "provider_detail": dict(detail or {}),
        "candidate_batch_ref": candidate_batch_ref,
        "accepted": bool(accepted),
        "failure_category": failure_category,
        "status": status,
        "error": error,
    }
    path = batch_dir / FREEZE_STEP2_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_step2(batch_dir: Path) -> list[dict]:
    path = batch_dir / FREEZE_STEP2_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]


def compare_step1(batch_dir: Path, expected: dict) -> dict:
    """**直接内容比对**（不重算摘要）：第一步冻结是否与给定快照逐字段一致。"""

    current = read_step1(batch_dir)
    differences = [
        key for key in sorted(set(current) | set(expected)) if current.get(key) != expected.get(key)
    ]
    return {"identical": not differences, "different_keys": differences}


# --------------------------------------------------------------------------- #
# 3. 可注入的模型响应提供者（默认本地替身；可选真实适配）
# --------------------------------------------------------------------------- #


@dataclass
class ModelResponse:
    requested_model: str
    raw_text: str
    served_model: str | None = None
    usage: dict | None = None
    source: str = "mock"
    error: str = ""
    #: 提供者侧可回查细节（finish_reason/价格版本/预留与结算/原响应摘录等；**不含 Key**）
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "requested_model": self.requested_model,
            "served_model": self.served_model,
            "usage": self.usage,
            "source": self.source,
            "error": self.error,
            "raw_text": self.raw_text,
        }


class ModelResponseProvider(Protocol):
    kind: str

    def respond(
        self,
        *,
        task_id: str,
        stage: str,
        attempt: int,
        messages: list[dict],
        requested_model: str,
        generation_params: dict,
    ) -> ModelResponse: ...


class ScriptedProvider:
    """本地脚本替身：按 (task_id, attempt) 返回预置响应。

    - 请求侧字段（`requested_model` / `generation_params`）**由调用方传入**（即第一步冻结值），
      替身只**记录收到的值**，不用自己初始化的 model 冒充请求；
    - 本地预算/脚本用尽属于**请求发出前**的阻断 → 抛 `ProviderBlocked`（不计尝试、不写调用后记录）；
    - 脚本里显式 `raise` 表示**已发出后的上游失败** → 抛普通异常（计一次失败尝试）。
    """

    kind = "scripted-local"

    def __init__(
        self,
        scripts: dict[str, list[dict]],
        *,
        served_model: str = "scripted-local-model",
        usage_per_call: dict | None = None,
        budget_calls: int | None = None,
    ) -> None:
        self.scripts = {key: list(value) for key, value in scripts.items()}
        self.served_model = served_model
        self.usage_per_call = usage_per_call
        self.budget_calls = budget_calls
        self.calls = 0
        self.seen_requests: list[dict] = []

    def respond(
        self,
        *,
        task_id: str,
        stage: str,
        attempt: int,
        messages: list[dict],
        requested_model: str,
        generation_params: dict,
    ) -> ModelResponse:
        self.seen_requests.append(
            {
                "task_id": task_id,
                "stage": stage,
                "attempt": attempt,
                "messages": messages,
                "requested_model": requested_model,
                "generation_params": dict(generation_params or {}),
            }
        )
        if self.budget_calls is not None and self.calls >= self.budget_calls:
            raise ProviderBlocked(f"{DEGRADE_BUDGET}: 本地预算触顶，未发出请求。")
        queue = self.scripts.get(task_id) or []
        if attempt - 1 >= len(queue):
            raise ProviderBlocked(
                f"{DEGRADE_SCRIPT_EXHAUSTED}: 脚本没有为 {task_id} 第 {attempt} 次准备响应，未发出请求。"
            )
        scripted = queue[attempt - 1]
        self.calls += 1
        if scripted.get("raise"):
            # 已发出后的上游失败 → 计一次失败尝试
            raise ProviderSentError(
                f"{DEGRADE_PROVIDER_ERROR}: {scripted['raise']}",
                detail={"transport_source": "mock"},
            )
        return ModelResponse(
            requested_model=requested_model,  # 请求侧字段由我方请求定义
            raw_text=json.dumps(scripted["body"], ensure_ascii=False),
            served_model=scripted.get("served_model", self.served_model),
            usage=dict(scripted.get("usage") or self.usage_per_call or {}) or None,
            source="mock",
        )


class ProviderSentError(FormalDependencyError):
    """请求**已发出**但失败/超时/未正常结束：计一次尝试并保留原响应与已知 usage。

    `raw_text`/`usage` 保存**实际收到**的候选 content 与已知 usage（没有收到正文时为 `None`/`""`），
    由 `evaluate_candidates` 原样写进尝试与第二步记录，**不硬写 None**。
    """

    def __init__(
        self,
        message: str,
        *,
        detail: dict | None = None,
        raw_text: str = "",
        usage: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.detail = dict(detail or {})
        self.raw_text = raw_text
        self.usage = usage


def _usage_from_dict(raw) -> Any:
    """把 usage 字典还原成 `aiadapter.client.Usage`（用于按 usage 结算本地占用）。"""

    from aiadapter.client import Usage

    if not isinstance(raw, dict):
        return None
    return Usage(
        prompt_tokens=raw.get("prompt_tokens"),
        cached_tokens=raw.get("cached_tokens"),
        miss_tokens=raw.get("miss_tokens"),
        completion_tokens=raw.get("completion_tokens"),
        total_tokens=raw.get("total_tokens"),
        consistent=bool(raw.get("consistent") or raw.get("known")),
    )


#: 真实适配当前**实际支持**的生成参数（其余字段必须显式拒绝，不能静默丢弃）
SUPPORTED_GENERATION_PARAMS = ("max_tokens", "temperature")


class RealAdapterProvider:
    """真实模型提供者：用**冻结的** messages / requested_model / generation_params 发一次请求。

    要点：

    - **请求侧**由我方请求定义：`requested_model` 与 `generation_params` 原样进请求体；
      返回的 `served_model` 另记，不覆盖请求侧（返回里缺失就记 `null`，不用请求/配置 model 冒充）；
    - **生成参数**：只支持 `max_tokens`/`temperature`；出现其它字段**显式拒绝**（未发送），
      `max_tokens` 非法也不退回默认值；
    - **共享预算**：走既有 `planning.ai_budget`（`AiBudget.current()` 那一份既有总预算），
      调用前按**保守上界**预留、调用后按真实 usage 结算本地占用；供应商可核实实扣仍是独立字段；
    - **未发送的阻断**（无 Key/价表缺失/输入超界/参数不支持/预算不足）→ `ProviderBlocked`：
      0 次尝试、无「调用后」记录；其中价表缺失（`InvalidInput`）同样归为未发送；
    - **已发送后的失败/超时/未正常结束** → `ProviderSentError`：计一次尝试，
      保留**完整**脱敏响应正文、候选 content、返回 model、finish_reason 与已知 usage；
    - 不做隐式重试；`finish_reason` 与 usage 严格解析沿用 `DeepSeekClient` 既有规则。
    """

    kind = "real-adapter"

    def __init__(
        self,
        *,
        config,
        client=None,
        transport=None,
        price=None,
        budget_getter=None,
        stage_label: str = CANDIDATE_STAGE,
    ) -> None:
        from aiadapter.client import DeepSeekClient

        self.config = config
        self.transport = transport
        self.client = client or DeepSeekClient(config, transport=transport)
        # 价表：显式给的优先；没给就用**配置里已核实**的价表（不要求用户另填一份）
        self.price = price if price is not None else (
            config.price_table if getattr(config.price_table, "configured", False) else None
        )
        self.budget_getter = budget_getter
        self.stage_label = stage_label
        self.calls = 0
        self.seen_requests: list[dict] = []

    # -- 内部：预算（复用既有 ai_budget，不新开额度） ------------------------- #
    def _budget(self):
        from planning import ai_budget

        return ai_budget, (self.budget_getter() if self.budget_getter else ai_budget.AiBudget.current())

    def _max_tokens(self, generation_params: dict) -> int:
        """`max_tokens` 只认**冻结值**：非法就拒绝，绝不静默换成默认值。"""

        from aiadapter.config import MAX_OUTPUT_TOKENS_LIMIT

        if "max_tokens" in generation_params:
            raw = generation_params["max_tokens"]
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise ProviderBlocked(
                    f"{DEGRADE_CONFIG_BLOCKED}: max_tokens={raw!r} 不是整数，未发出请求。"
                ) from None
            if not 1 <= value <= MAX_OUTPUT_TOKENS_LIMIT:
                raise ProviderBlocked(
                    f"{DEGRADE_CONFIG_BLOCKED}: max_tokens={value} 超出 1..{MAX_OUTPUT_TOKENS_LIMIT}，未发出请求。"
                )
            return value
        return int(self.config.max_output_tokens)

    def _check_generation_params(self, generation_params: dict) -> None:
        unsupported = sorted(set(generation_params) - set(SUPPORTED_GENERATION_PARAMS))
        if unsupported:
            raise ProviderBlocked(
                f"{DEGRADE_CONFIG_BLOCKED}: 生成参数 {unsupported} 当前适配未支持"
                f"（仅支持 {list(SUPPORTED_GENERATION_PARAMS)}），未发出请求。"
            )

    def respond(
        self,
        *,
        task_id: str,
        stage: str,
        attempt: int,
        messages: list[dict],
        requested_model: str,
        generation_params: dict,
    ) -> ModelResponse:
        ai_budget, budget = self._budget()
        params = dict(generation_params or {})
        is_mock = getattr(self.client.transport, "name", "") == "mock"
        transport_source = getattr(self.client.transport, "name", "") or "unknown"

        # ---- 1) 未发送的阻断 ----
        if not is_mock:
            blockers = self.config.live_blockers()
            if blockers:
                raise ProviderBlocked(f"{DEGRADE_CONFIG_BLOCKED}: {'；'.join(blockers)}（未发出请求）")
        size = self.config.message_bytes(messages)
        if size > self.config.max_input_bytes:
            raise ProviderBlocked(
                f"{DEGRADE_CONFIG_BLOCKED}: 输入约 {size} 字节超过上界 {self.config.max_input_bytes}（未发出请求）"
            )
        self._check_generation_params(params)
        max_tokens = self._max_tokens(params)

        # ---- 2) 调用前：按保守上界预留（共享预算） ----
        before = budget
        try:
            reservation = ai_budget.estimate_reservation(
                budget=before,
                input_token_upper_bound=self.config.input_upper_bound_tokens(),
                max_output_tokens=max_tokens,
                stage=self.stage_label,
                price=self.price,
            )
        except Exception as exc:  # noqa: BLE001 - 价表两边都缺 → 未发送
            raise ProviderBlocked(
                f"{DEGRADE_CONFIG_BLOCKED}: 无法估算预留（{type(exc).__name__}: {exc}），未发出请求。"
            ) from None
        if not ai_budget.reserve(reservation):
            raise ProviderBlocked(
                f"{DEGRADE_BUDGET}: 共享预算不足（剩余 {before.remaining_micros} 微元，"
                f"需预留 {reservation.micros}），未发出请求。"
            )

        self.seen_requests.append(
            {
                "task_id": task_id,
                "stage": stage,
                "attempt": attempt,
                "requested_model": requested_model,
                "generation_params": params,
                "messages": messages,
                "call_uid": reservation.call_uid,
                "transport_source": transport_source,
            }
        )

        # ---- 3) 发送（一次请求，无隐式重试） ----
        self.calls += 1
        result = self.client.chat_messages(
            messages=messages,
            model=requested_model,
            max_tokens=max_tokens,
            temperature=params.get("temperature"),
        )

        # 成功时 `ClientResult.raw` 为 None，原始调用在 `ChatResult.raw` 上
        raw_call = result.raw if result.raw is not None else getattr(result.chat, "raw", None)

        def _settle(usage_obj, *, unknown_reason: str = "") -> dict:
            micros = ai_budget.micros_from_usage(reservation=reservation, usage=usage_obj)
            settled = ai_budget.settle(
                reservation=reservation, actual_micros=micros, usage=usage_obj, note=unknown_reason
            )
            return {
                "reserved_micros": reservation.micros,
                "settled_micros": settled.get("charged_micros"),
                "cost_basis": settled.get("cost_basis"),
                "unknown_reason": "" if micros is not None else (unknown_reason or "usage 未知，保留保守占用"),
            }

        def _detail(extra: dict) -> dict:
            """提供者侧细节：**完整**脱敏响应正文 + 返回侧字段（缺失即 null）。"""

            raw = raw_call
            body_text = getattr(raw, "body_text", None)
            detail = {
                "provider": self.kind,
                "transport_source": transport_source,
                "requested_model": requested_model,
                "generation_params": params,
                "http_status": getattr(raw, "status_code", None),
                "price_version": reservation.price_version,
                "budget_micros_before": before.remaining_micros,
                "request_excerpt": getattr(raw, "request_excerpt", ""),
                # 完整脱敏保存；传输层若按 max_response_bytes 截断则留标志
                "raw_response_text": None if body_text is None else redact(body_text, limit=None),
                "response_truncated": bool(getattr(raw, "truncated", False)),
                "served_model": None,
                "finish_reason": "",
                "usage": None,
                "candidate_content": None,
            }
            detail.update(extra)
            return detail

        def _parse_body() -> dict:
            """从原始正文里取 content/model/finish_reason（复用既有解析；成功与失败都要用）。"""

            from aiadapter.client import parse_chat_body

            body_text = getattr(raw_call, "body_text", None)
            if not body_text:
                return {}
            parsed, error = parse_chat_body(body_text)
            return {} if error is not None else parsed

        # ---- 4) 分类与结算 ----
        if result.chat is None:
            parsed = _parse_body()
            usage_obj = _usage_from_detail(result.detail) or (
                parsed.get("usage") if parsed.get("usage") is not None else None
            )
            cost = _settle(usage_obj)
            known_usage = usage_obj.as_dict() if usage_obj is not None and getattr(usage_obj, "known", False) else None
            served = parsed.get("model") or None
            detail = _detail(
                {
                    "error_code": result.error_code,
                    "error_message": redact(result.error_message or ""),
                    "finish_reason": str(parsed.get("finish_reason") or ""),
                    "served_model": served,
                    "usage": known_usage,
                    "candidate_content": parsed.get("content"),
                    "unknown_reason": ""
                    if known_usage
                    else (cost.get("unknown_reason") or "未收到可解析正文或 usage 未知"),
                    **cost,
                }
            )
            raise ProviderSentError(
                f"{DEGRADE_PROVIDER_ERROR}: {result.error_code}：{redact(result.error_message or '')}",
                detail=detail,
                raw_text=parsed.get("content") or "",
                usage=known_usage,
            )

        parsed_ok = _parse_body()
        # 返回 model 只认**响应正文里的**值；缺失就 null，不用请求/配置 model 冒充
        served_model = parsed_ok.get("model") or None
        usage_dict = result.chat.usage.as_dict()
        cost = _settle(result.chat.usage)
        detail = _detail(
            {
                "finish_reason": result.chat.finish_reason,
                "served_model": served_model,
                "usage": usage_dict,
                "candidate_content": result.chat.content,
                **cost,
            }
        )
        return ModelResponse(
            requested_model=requested_model,
            raw_text=result.chat.content,
            served_model=served_model,
            usage=usage_dict,
            # 来源以**本次实际使用的传输**为准（真实传输与假传输各自一致）
            source=transport_source,
            detail=detail,
        )


def _usage_from_detail(detail: dict | None):
    """从未成功结果的 `detail["usage"]` 里还原 usage（截断但仍知道用量的情况）。"""

    raw = (detail or {}).get("usage")
    return _usage_from_dict(raw)


def real_provider_from_config(config=None, *, transport=None, price=None, budget_getter=None):
    """**明确选择**真实适配的入口：给定配置就用它，否则读服务端配置（需 Key/价表齐全才可发请求）。"""

    if config is None:
        from aiadapter.config import load_config

        config = load_config()
    if price is None:
        price = config.price_table if getattr(config.price_table, "configured", False) else None
    return RealAdapterProvider(
        config=config, transport=transport, price=price, budget_getter=budget_getter
    )


# --------------------------------------------------------------------------- #
# 4. 候选评价与有界反馈
# --------------------------------------------------------------------------- #

def _candidate_adapters() -> dict:
    """惰性导入既有适配（Django 设置只在需要时初始化）；缺函数就显式报错，不自行复制规则。

    只复用**解析/核算/派生/初始化注入**四处；**不**使用 `_candidate_context`
    （它会先查 Place 主库、失败再吞错回退，且回退内容缺必要字段）。
    """

    import os

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    try:
        import django

        django.setup()
    except Exception:  # noqa: BLE001 - 已初始化或无需初始化
        pass

    from planning import ai_services

    required = ("_verify_candidate", "_derive_candidate", "_with_seeds")
    missing = [name for name in required if not hasattr(ai_services, name)]
    if missing:
        raise FormalDependencyError(
            f"既有候选适配缺少函数 {missing}；本模块依赖它们，拒绝自行复制业务规则。"
        )
    return {
        "verify": ai_services._verify_candidate,
        "derive": ai_services._derive_candidate,
        "with_seeds": ai_services._with_seeds,
    }


def _snapshot_context(search_input, *, feedback: Sequence[str]) -> str:
    """上下文**直接来自完整输入快照**（`input_to_dict`），不查数据库、不重写业务规则。

    快照里已含：节点（门票/游玩/开放窗口/预约/可休息/兴趣标签）、有向路段、预算与时间窗、
    兴趣标签、预约声明、休息区间、固定顺序、执行截面与已付款等。
    """

    from routesearch import input_to_dict

    lines = [
        "以下是本任务**冻结的完整输入快照**（JSON，字段含义同系统内部约定）：",
        json.dumps(input_to_dict(search_input), ensure_ascii=False, sort_keys=True),
    ]
    if feedback:
        lines.append("上一次的反馈（具体约束与偏差）：" + "；".join(feedback))
    return "\n".join(lines)


def _feedback_messages(
    *,
    search_input,
    feedback: Sequence[str],
    previous_raw: str | None,
    frozen_prompt: dict | None,
    prompt_stage: str,
) -> list[dict]:
    """构建下一轮 messages：**冻结的系统提示/模板** + 完整输入快照 + 上一轮原始回答 + 具体失败。

    `frozen_prompt` 来自第一步冻结（`step1["prompt"]`）；没有冻结（例如单元测试直接调用）时
    才退回当前模板，并明确标注。
    """

    from aiadapter.prompts import build_messages

    context = _snapshot_context(search_input, feedback=feedback)
    if frozen_prompt:
        system_prompt = frozen_prompt.get("system_prompt") or ""
        user_template = frozen_prompt.get("user_template") or "请给出候选景点顺序（JSON：order 数组）。"
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_template},
        ]
    else:
        messages = build_messages(prompt_stage, user_text="请给出候选景点顺序（JSON：order 数组）。")
        messages = [dict(item) for item in messages]

    if previous_raw is not None:
        messages.append(
            {
                "role": "assistant",
                "content": previous_raw,
            }
        )
        messages.append(
            {
                "role": "user",
                "content": "上一次的回答未通过校验/核算，具体问题："
                + ("；".join(feedback) or "未知")
                + "。请据此修正后重新给出候选顺序（JSON：order 数组）。",
            }
        )
    messages.append({"role": "user", "content": context})
    return messages


def _calc_conflicts(evaluation: dict) -> list[str]:
    codes = list(evaluation.get("conflict_codes") or [])
    codes += [str(item) for item in (evaluation.get("adapter_conflicts") or [])]
    return codes


def _cost_from_detail(detail: dict | None) -> dict:
    """把提供者细节里的预留/结算映射到费用三分字段（实扣仍留 `null`）。"""

    detail = detail or {}
    return {
        "local_reservation_micros": detail.get("reserved_micros"),
        "estimated_by_frozen_price_micros": detail.get("settled_micros"),
        "actual_verifiable_micros": None,
        "cost_basis": detail.get("cost_basis"),
        "price_version": detail.get("price_version"),
        "unknown_reason": detail.get("unknown_reason", ""),
    }


def evaluate_candidates(
    *,
    binding: TaskBinding,
    provider: ModelResponseProvider,
    batch_dir: Path | None = None,
    candidate_batch_ref: str = "",
    prompt_stage: str = CANDIDATE_STAGE,
    requested_model: str = "",
    generation_params: dict | None = None,
    frozen_prompt: dict | None = None,
    record_label: str = SELF_CHECK_LABEL,
    recovery_only: bool = False,
) -> dict:
    """候选评价与**有界反馈**：首份 + 最多两次反馈；失败才反馈、通过即停。

    - 请求侧字段（`requested_model` / `generation_params`）**每次都用第一步冻结值**传给提供者；
      响应里自称的 requested_model **不会**覆盖我方请求定义；
    - messages 用**冻结的系统提示/模板** + 完整输入快照 + 上一轮原始回答 + 具体失败；
    - **请求发出前的本地阻断**（预算/配置/脚本用尽）不计尝试、不写调用后记录，只记 `not_requested`；
    - 已发出后的上游异常计**一次失败尝试**并保留错误。
    """

    from aiadapter.errors import AiSchemaError
    from aiadapter.schema import parse_candidate_order

    adapters = _candidate_adapters()
    search_input = binding.search_input
    allowed = set(search_input.searchable_ids)
    must_visit = set(search_input.searchable_must_visit_ids)
    allow_empty = not search_input.searchable_ids
    params = dict(generation_params or {})

    attempts: list[dict] = []
    derived: dict | None = None
    feedback: list[str] = []
    passed_order: tuple[str, ...] | None = None
    requested = requested_model
    served_model: str | None = None
    usage: dict | None = None
    model_ms = 0.0
    calc_ms = 0.0
    provider_error = ""
    not_requested_reason = ""
    previous_raw: str | None = None
    request_started = time.perf_counter()
    persisted_entries: dict[int, dict] = {}
    if batch_dir is not None:
        persisted_entries = {
            int(entry["attempt"]): entry
            for entry in read_step2(batch_dir)
            if entry.get("task_id") == binding.task_id
            and entry.get("stage") == prompt_stage
            and entry.get("candidate_batch_ref") == candidate_batch_ref
        }
    recovered_persisted_attempt = False

    for attempt in range(1, MAX_FEEDBACK_ROUNDS + 2):  # 1..3 → 首份 + 两次反馈
        messages = _feedback_messages(
            search_input=search_input,
            feedback=feedback,
            previous_raw=previous_raw,
            frozen_prompt=frozen_prompt,
            prompt_stage=prompt_stage,
        )
        saved = persisted_entries.get(attempt)
        used_persisted = saved is not None
        if saved is not None:
            recovered_persisted_attempt = True
            served_model = saved.get("served_model")
            usage = saved.get("usage")
            if saved.get("status") == "provider_error":
                provider_error = saved.get("error") or saved.get("failure_category") or "provider_error"
                attempts.append(
                    {
                        "attempt": attempt,
                        "status": "provider_error",
                        "error_code": saved.get("failure_category") or "PROVIDER_ERROR",
                        "message": provider_error,
                        "requested_model": saved.get("requested_model") or requested,
                        "generation_params": params,
                        "served_model": saved.get("served_model"),
                        "usage": saved.get("usage"),
                        "source": saved.get("source") or "",
                        "raw_text": saved.get("raw_text") or "",
                        "detail": dict(saved.get("provider_detail") or {}),
                    }
                )
                break
            response = ModelResponse(
                requested_model=saved.get("requested_model") or requested,
                raw_text=saved.get("raw_text") or "",
                served_model=saved.get("served_model"),
                usage=saved.get("usage"),
                source=saved.get("source") or "",
                detail=dict(saved.get("provider_detail") or {}),
            )
        else:
            if recovery_only:
                raise FormalDependencyError(
                    f"候选汇总恢复缺少必要的第二步记录：{binding.task_id} attempt={attempt}；拒绝重发请求。"
                )
            started = time.perf_counter()
            try:
                response = provider.respond(
                    task_id=binding.task_id,
                    stage=prompt_stage,
                    attempt=attempt,
                    messages=messages,
                    requested_model=requested,
                    generation_params=params,
                )
            except ProviderBlocked as exc:
                # 请求**没有发出**：不计尝试、不写调用后记录
                not_requested_reason = str(exc).split(":", 1)[0]
                provider_error = str(exc)
                break
            except Exception as exc:  # noqa: BLE001 - 已发出后的上游失败 → 计一次失败尝试
                provider_error = f"{type(exc).__name__}: {exc}"
                detail = dict(getattr(exc, "detail", {}) or {})
                sent_raw = getattr(exc, "raw_text", "") or ""
                sent_usage = getattr(exc, "usage", None)
                sent_source = detail.get("transport_source") or ""
                attempts.append(
                    {
                        "attempt": attempt,
                        "status": "provider_error",
                        "error_code": "PROVIDER_ERROR",
                        "message": str(exc),
                        "requested_model": requested,
                        "generation_params": params,
                        "served_model": detail.get("served_model"),
                        "usage": sent_usage,
                        "source": sent_source,
                        "raw_text": sent_raw,
                        "detail": detail,
                    }
                )
                if batch_dir is not None:
                    append_after_call(
                        batch_dir,
                        task_id=binding.task_id,
                        stage=prompt_stage,
                        attempt=attempt,
                        raw_text=sent_raw,
                        requested_model=requested,
                        served_model=detail.get("served_model"),
                        usage=sent_usage,
                        candidate_batch_ref=candidate_batch_ref,
                        accepted=False,
                        failure_category="PROVIDER_ERROR",
                        status="provider_error",
                        error=str(exc),
                        detail=detail,
                        cost=_cost_from_detail(detail),
                        source=sent_source,
                        record_label=record_label,
                    )
                break
            model_ms += (time.perf_counter() - started) * 1000
        served_model = response.served_model
        usage = response.usage
        previous_raw = response.raw_text

        entry: dict = {
            "attempt": attempt,
            "raw_text": response.raw_text,
            # 请求侧字段来自我方请求定义（冻结值），不被响应自称覆盖
            "requested_model": requested,
            "generation_params": params,
            "served_model": response.served_model,
            "usage": response.usage,
            "source": response.source,
            "detail": dict(response.detail or {}),
        }
        raw_payload: Any = None
        try:
            raw_payload = json.loads(response.raw_text)
        except json.JSONDecodeError as exc:
            entry.update({"status": "parse_error", "error_code": "JSON_INVALID", "message": str(exc)})
            feedback.append(f"输出不是合法 JSON：{exc}")
        else:
            try:
                candidate = parse_candidate_order(
                    raw_payload,
                    allowed_ids=allowed,
                    require_must_visit=must_visit,
                    allow_empty=allow_empty,
                )
            except AiSchemaError as exc:
                entry.update(
                    {
                        "status": "rejected",
                        "error_code": exc.code,
                        "message": str(exc),
                        "order": list(raw_payload.get("order", []))
                        if isinstance(raw_payload, dict)
                        else [],
                    }
                )
                derived_result = adapters["derive"](
                    exc, raw_payload, search_input=search_input, attempt=attempt, is_mock=True
                )
                if derived_result.get("derived"):
                    derived = dict(derived_result["derived"])
                    derived["candidate_batch_ref"] = candidate_batch_ref
                feedback.append(f"{exc.code}：{exc.message}")
            else:
                entry["order"] = list(candidate.order)
                calc_started = time.perf_counter()
                evaluation = adapters["verify"](candidate.order, search_input=search_input)
                calc_ms += (time.perf_counter() - calc_started) * 1000
                entry["evaluation"] = evaluation
                entry["failure_categories"] = _calc_conflicts(evaluation)
                if evaluation["formally_passed"]:
                    entry["status"] = "passed"
                    passed_order = tuple(candidate.order)
                else:
                    entry["status"] = "calc_failed"
                    feedback.append(
                        "核算未通过：" + ("、".join(_calc_conflicts(evaluation)) or "未知原因")
                    )
        attempts.append(entry)

        if batch_dir is not None and not used_persisted:
            append_after_call(
                batch_dir,
                task_id=binding.task_id,
                stage=prompt_stage,
                attempt=attempt,
                raw_text=response.raw_text,
                requested_model=requested,
                served_model=response.served_model,
                usage=response.usage,
                candidate_batch_ref=candidate_batch_ref,
                accepted=entry["status"] == "passed",
                failure_category=entry.get("error_code", "")
                or ",".join(entry.get("failure_categories") or []),
                status=entry["status"],
                detail=dict(response.detail or {}),
                cost=_cost_from_detail(response.detail),
                source=response.source,
                record_label=record_label,
            )
        if passed_order is not None:
            break

    return {
        "candidate_batch_ref": candidate_batch_ref,
        "requested_model": requested,
        "generation_params": params,
        "served_model": served_model,
        "usage": usage,
        "attempts": attempts,
        "attempt_count": len(attempts),
        "raw_candidate": next((item.get("order") for item in attempts if item.get("order")), None),
        "raw_candidate_legal": any(
            item.get("status") in ("passed", "calc_failed") for item in attempts
        ),
        "passed_order": list(passed_order) if passed_order is not None else None,
        "derived_seed_route": derived,
        "feedback_rounds_used": max(0, len(attempts) - 1),
        "ai_passed": passed_order is not None,
        "provider_error": provider_error,
        "not_requested_reason": not_requested_reason,
        "request_started_at": request_started,
        "request_started_process": None if recovered_persisted_attempt else os.getpid(),
        "model_generation_ms": None if recovered_persisted_attempt else round(model_ms, 3),
        "candidate_calculation_ms": None if recovered_persisted_attempt else round(calc_ms, 3),
        "recovered_persisted_attempts": sum(
            1 for item in attempts if int(item.get("attempt", 0)) in persisted_entries
        ),
    }


def injection_route_for(result: dict) -> tuple[list[str] | None, str, str]:
    """B 组可注入的初始化种子：**只接受合法候选或可解释的修复种子**。

    返回 `(route, kind, note)`：

    - 通过核算的候选 → `passed_candidate`；
    - 合法但核算未通过的候选 → `legal_candidate_calc_failed`（**可作种子，但不代表 AI 通过**）；
    - 修复后的派生个体 → `derived_seed`；
    - **合法的空路线**（仅返程场景）→ `legal_empty_route`（route 为 `[]`，不是 None）；
    - 没有任何合法候选 → `no_legal_candidate`（route 为 `None`，B 组按无 AI 退化）。

    原始非法顺序**永不**作为注入来源。
    """

    if result.get("passed_order") is not None:
        route = list(result["passed_order"])
        return (route, INJECT_PASSED if route else INJECT_EMPTY_LEGAL, "")
    if result.get("raw_candidate_legal") and result.get("raw_candidate") is not None:
        return (list(result["raw_candidate"]), INJECT_LEGAL_UNPASSED, "")
    derived = (result.get("derived_seed_route") or {}).get("order")
    if derived is not None:
        return (list(derived), INJECT_DERIVED, "")
    return (None, INJECT_NONE, "没有任何合法候选（原始候选被拒绝且无法修复），B 组按无 AI 退化")


# --------------------------------------------------------------------------- #
# 5. 默认响应脚本（**已知手写路线**，不在运行时用待测核算器挑路）
# --------------------------------------------------------------------------- #


def default_scripts() -> dict[str, list[dict]]:
    """默认自检脚本：直接用 `experiments.fixtures` 里**人工手写**的具体路线。

    用途说明（不运行时试探、不吞错选路）：

    - 每任务第一条 = 该任务夹具里的人工合法路线 → 覆盖「一次通过」；
    - T02：先用「缺必去」的手写路线，再用合法路线 → 覆盖「反馈后修复」；
    - T03：先用刻意**非法**（重复编码）的手写路线，再用合法路线 → 覆盖「拒绝 + 反馈」；
    - T08：仅返程任务手写候选为空集 → 覆盖「合法空路线」；
    - 其余任务按其手写路线如实评价：**不可能通过的任务就如实失败**，不硬造结论。
    """

    scripts: dict[str, list[dict]] = {}
    for spec in task_defs.TASKS:
        task_id = spec.task_id
        legal = list(fixture_defs.FIXTURE_ROUTES.get(task_id, ()))
        illegal = list(fixture_defs.ILLEGAL_CANDIDATES.get(task_id, ()))
        queue: list[dict] = []
        if task_id == "T02-initial-must-visit-c" and len(legal) >= 2:
            queue.append({"body": {"order": list(legal[1]), "reason": "手写：缺必去（应触发反馈）"}})
            queue.append({"body": {"order": list(legal[0]), "reason": "手写：补上必去"}})
        elif task_id == "T03-initial-tight-budget" and illegal:
            queue.append(
                {"body": {"order": list(illegal[0]), "reason": "手写：刻意重复编码（应被拒绝）"}}
            )
            queue.append({"body": {"order": list(legal[0]), "reason": "手写：合法候选"}})
        elif legal:
            queue.append({"body": {"order": list(legal[0]), "reason": "手写夹具路线"}})
        else:
            queue.append({"body": {"order": [], "reason": "手写：仅返程任务，合法空路线"}})
        scripts[task_id] = queue
    return scripts


# --------------------------------------------------------------------------- #
# 6. 运行 200 个计划逻辑运行
# --------------------------------------------------------------------------- #


def plan_runs() -> list[tuple[str, str, int]]:
    return runner_module.planned_run_keys()


def plan_runs_from_step1(step1: dict) -> list[tuple[str, str, int]]:
    """**本批计划**：用冻结的任务 ID × 组别 × 种子构造（续跑不再依赖当前 `tasks.py`）。"""

    task_ids = [row["task_id"] for row in step1["inputs"]]
    seeds = [int(seed) for seed in step1["seeds"]]
    groups = list(step1["rules"]["groups"].keys())
    return [(task_id, group, seed) for task_id in task_ids for seed in seeds for group in groups]


def params_from_step1(step1: dict):
    """**本批 GA 参数**：从冻结值重建（续跑不再用当前 `task_defs.PARAMS`）。"""

    from routesearch.model import SearchParams

    return SearchParams(**step1["params"])


def stratum_map_from_step1(step1: dict) -> dict[str, str]:
    return {row["task_id"]: row["stratum"] for row in step1["inputs"]}


def stratum_of(task_id: str) -> str:
    return binding_by_id()[task_id].stratum


def run_one(
    *,
    binding: TaskBinding,
    group: str,
    seed: int,
    candidates: dict | None,
    batch_id: str,
    attempt: int = 1,
    search: Callable | None = None,
    params: Any | None = None,
    record_label: str = SELF_CHECK_LABEL,
    group_labels: dict[str, str] | None = None,
    group_definitions: dict[str, dict] | None = None,
) -> dict:
    """跑一次逻辑运行：A 组不注入候选；B 组按固定位置注入**合法**候选（修复后的初始化种子）。

    - 输入来自 `binding.search_input`（**冻结快照**）；
    - GA 参数来自 `params`（续跑用**冻结参数**；未传则用当前工程默认）。
    """

    from routesearch import run_measured_search

    adapters = _candidate_adapters()
    params = params or task_defs.PARAMS
    inject = group == task_defs.GROUP_FIXTURE
    route: list[str] | None = None
    injection_kind = INJECT_NONE
    injection_note = ""
    if inject and candidates:
        route, injection_kind, injection_note = injection_route_for(candidates)

    search_input = binding.search_input
    injected = False
    if inject and route:
        search_input = adapters["with_seeds"](
            search_input,
            seed_routes=(tuple(route),),
            seed_sources=(candidates.get("candidate_batch_ref", ""),),
        )
        injected = True
    elif inject and route == []:
        # 合法空路线（仅返程场景）：引擎不接收空种子，按无注入执行但**不算退化**
        injection_note = injection_note or "空路线合法（仅返程场景）；引擎不接收空种子，按无注入执行"

    # 退化判定以注入种类为准（非法候选 → 无合法候选 → 无 AI 退化）
    if inject:
        degraded = (
            bool(candidates.get("ai_degraded"))
            if "ai_degraded" in (candidates or {})
            else injection_kind == INJECT_NONE
        )
    else:
        degraded = False
    degrade_reason = (candidates or {}).get("degrade_reason") if degraded else None
    if degraded and not degrade_reason:
        degrade_reason = DEGRADE_CANDIDATE_REJECTED

    runner = search or run_measured_search
    started = time.perf_counter()
    run = runner(search_input, params, seed=seed)
    searched = time.perf_counter()
    outcome = run.outcome
    best_evaluation = outcome.best_evaluation
    calculation = runner_module._calc_payload(
        best_evaluation.result if best_evaluation is not None else None
    )
    diagnostic = outcome.best_diagnostic
    serialized = time.perf_counter()

    quality = None
    if best_evaluation is not None:
        quality = {
            "interest_score": best_evaluation.interest_score,
            "planned_count": best_evaluation.planned_count,
            "drive_seconds": best_evaluation.drive_seconds,
        }
    status = STATUS_SUCCEEDED if outcome.succeeded else STATUS_NO_FEASIBLE
    definition = dict((group_definitions or {}).get(group) or {})
    return {
        "kind": KIND_COMPLETE,
        "record_schema": RECORD_SCHEMA,
        "label": record_label,
        "batch_id": batch_id,
        "run_key": runner_module.run_key(binding.task_id, group, seed),
        "task_id": binding.task_id,
        "task_title": binding.spec.title,
        "stratum": binding.stratum,
        "group": group,
        "arm_id": definition.get("arm_id") or ("A" if group == task_defs.GROUP_RANDOM else "B"),
        "group_label": (group_labels or task_defs.GROUP_LABELS)[group],
        "candidate_source": definition.get(
            "candidate_source",
            "none" if group == task_defs.GROUP_RANDOM else "manual_fixture",
        ),
        "seed": int(seed),
        "attempt": int(attempt),
        "fault_injected": binding.fault_injected,
        "fault_kind": binding.fault_kind,
        "fault_point": dict(binding.fault_point),
        "input_binding": binding.binding.as_dict(),
        # 候选：A 组不注入；B 组只注入合法候选或修复种子
        "injected": injected,
        "injection_kind": injection_kind if inject else "",
        "injection_note": injection_note,
        "injected_seed_route": list(route) if injected and route else [],
        "candidate_batch_ref": candidates.get("candidate_batch_ref") if candidates else None,
        "candidate_ai_passed": bool(candidates.get("ai_passed")) if candidates else None,
        "ai_degraded": degraded,
        "ai_degrade_reason": degrade_reason,
        # 结论
        "status": status,
        "stop_reason": outcome.stop_reason,
        "formally_passed": bool(outcome.succeeded),
        "best_order": list(outcome.best.route) if outcome.best is not None else [],
        "quality": quality,
        "best_diagnostic": diagnostic.summary() if diagnostic is not None else None,
        "calculation": calculation,
        "counts": dict(outcome.counts),
        # 计时：只记真实测量；未执行独立重放 → null + 原因
        "timing": {
            "search_ms": round((searched - started) * 1000, 3),
            "replay_ms": None,
            "replay_note": REPLAY_NOT_MEASURED,
            "serialize_ms": round((serialized - searched) * 1000, 3),
            "ga_ms": int(outcome.duration_ms),
            "note": (
                "搜索耗时来自搜索本身；序列化单独记但**不是**重放；"
                "首次端到端按任务统计（见候选批次），不在每次运行重复计"
            ),
        },
    }


def append_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]


def latest_by_run(records: list[dict]) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for record in records:
        latest[record["run_key"]] = record
    return latest


def is_final_failure(record: dict) -> bool:
    """正常失败与终态超时**不重跑**。"""

    if record.get("kind") == KIND_COMPLETE and record.get("status") == STATUS_NO_FEASIBLE:
        return True
    return record.get("stop_reason") in {"wall_clock_exhausted", "budget_exhausted"}


def is_retryable(record: dict) -> bool:
    """异常与中断**允许**重试（且保留旧 attempt）。"""

    return record.get("kind") in (KIND_FAILED, KIND_START)


def should_skip(record: dict | None) -> bool:
    """续跑跳过规则：已完成（含正常失败与终态超时）都跳过；只有异常/中断要重试。"""

    if record is None:
        return False
    if record.get("kind") == KIND_COMPLETE:
        return True
    return not is_retryable(record)


# --------------------------------------------------------------------------- #
# 7. 汇总与报告
# --------------------------------------------------------------------------- #

CATEGORY_LABELS = {
    runner_module.CATEGORY_SUCCEEDED: "核算通过",
    runner_module.CATEGORY_CONSTRAINT_FAILED: "预算内未发现可行解·约束不满足（核算完整）",
    runner_module.CATEGORY_MISSING_CATALOG: "预算内未发现可行解·关键资料缺失/未知金额",
    runner_module.CATEGORY_NO_FEASIBLE_UNKNOWN: "预算内未发现可行解·无法判定类别",
    runner_module.CATEGORY_ANOMALY: "异常",
    runner_module.CATEGORY_INTERRUPTED: "中断/未执行",
}

PAIRING_BOTH = "both_succeeded"
PAIRING_ONE = "one_side_succeeded"
PAIRING_BOTH_FAILED = "both_failed"
PAIRING_PENDING = "not_yet_completed"

#: 未执行原因
NOT_EXECUTED = "not_executed"


def categorize(record: dict | None) -> str:
    """复用**既有**分类规则（按 `fully_calculable`/冲突字段细分失败类别）。"""

    if record is None:
        return NOT_EXECUTED
    return runner_module.categorize(record)


def _quality_key(record: dict) -> tuple | None:
    """词典序：兴趣分最大 → 计划景点数最大 → 交通耗时最小；**未知不补 0**（返回 None 表示不参与比较）。"""

    quality = record.get("quality") or {}
    interest = quality.get("interest_score")
    planned = quality.get("planned_count")
    drive = quality.get("drive_seconds")
    if interest is None or planned is None or drive is None:
        return None
    return (-interest, -planned, drive)


def _pair_rows(
    records_by_key: dict[str, dict], *, plan: Sequence[tuple[str, str, int]] | None = None
) -> list[dict]:
    """按 (任务, 种子) 配对：**覆盖本批全部计划配对**（未执行的记为尚未完成）。"""

    groups_by_pair: dict[str, dict[str, dict]] = {}
    for task_id, group, seed in list(plan or plan_runs()):
        pair_key = f"{task_id}|{seed}"
        key = runner_module.run_key(task_id, group, seed)
        groups_by_pair.setdefault(pair_key, {})[group] = records_by_key.get(key)

    rows: list[dict] = []
    for pair_key, groups in sorted(groups_by_pair.items()):
        task_id, seed = pair_key.split("|")
        a = groups.get(task_defs.GROUP_RANDOM)
        b = groups.get(task_defs.GROUP_FIXTURE)
        a_cat = categorize(a)
        b_cat = categorize(b)
        a_ok = a_cat == runner_module.CATEGORY_SUCCEEDED
        b_ok = b_cat == runner_module.CATEGORY_SUCCEEDED
        pending = a_cat in (NOT_EXECUTED, runner_module.CATEGORY_ANOMALY, runner_module.CATEGORY_INTERRUPTED) or b_cat in (
            NOT_EXECUTED,
            runner_module.CATEGORY_ANOMALY,
            runner_module.CATEGORY_INTERRUPTED,
        )
        if pending:
            bucket = PAIRING_PENDING
        elif a_ok and b_ok:
            bucket = PAIRING_BOTH
        elif a_ok or b_ok:
            bucket = PAIRING_ONE
        else:
            bucket = PAIRING_BOTH_FAILED

        row = {
            "pair_key": pair_key,
            "task_id": task_id,
            "seed": int(seed),
            "bucket": bucket,
            "A_category": a_cat,
            "B_category": b_cat,
            "quality_comparable": False,
            "lexicographic_better": None,
            "A": (a or {}).get("quality"),
            "B": (b or {}).get("quality"),
            "quality_unknown_note": "",
        }
        if bucket == PAIRING_BOTH:
            key_a = _quality_key(a)
            key_b = _quality_key(b)
            if key_a is None or key_b is None:
                row["quality_unknown_note"] = "质量存在未知项 → 不参与优劣比较（未知不补 0）"
            else:
                row["quality_comparable"] = True
                row["lexicographic_better"] = (
                    "equal" if key_a == key_b else ("B" if key_b < key_a else "A")
                )
        rows.append(row)
    return rows


def summarize(
    records: list[dict],
    *,
    batch_id: str,
    plan: Sequence[tuple[str, str, int]] | None = None,
    strata: dict[str, str] | None = None,
    step2: Sequence[dict] = (),
    candidate_batches: dict | None = None,
    label: str = SELF_CHECK_LABEL,
    experiment_kind: str = "offline_selfcheck",
    group_labels: dict[str, str] | None = None,
) -> dict:
    """汇总：分母、分层（正常/故障、初始/剩余、按任务）、配对与质量、AI 侧统计、计时语义。

    - **计划与分层由调用方传入**（续跑用冻结计划/分层），不在汇总里重新读当前样例；
    - 候选尝试与 usage 从**第二步持久化记录**按候选批次去重统计，**不从 10 个种子的 GA 行加总**。
    """

    latest = latest_by_run(records)
    plan = list(plan or plan_runs())
    strata = dict(strata or {task_id: stratum_of(task_id) for task_id in {item[0] for item in plan}})
    planned_keys = [runner_module.run_key(*item) for item in plan]
    categories = {key: categorize(latest.get(key)) for key in planned_keys}
    batches = candidate_batches or {}

    by_status: dict[str, int] = {}
    by_task: dict[str, dict[str, int]] = {}
    for key, category in categories.items():
        task_id = key.split("|")[0]
        by_status[category] = by_status.get(category, 0) + 1
        by_task.setdefault(task_id, {})
        by_task[task_id][category] = by_task[task_id].get(category, 0) + 1

    by_scope: dict[str, dict[str, int]] = {"normal_160": {}, "fault_40": {}}
    by_mode: dict[str, dict[str, int]] = {"initial": {}, "remaining": {}}
    for key, category in categories.items():
        task_id = key.split("|")[0]
        scope = "fault_40" if strata.get(task_id) == "fault" else "normal_160"
        mode = "remaining" if strata.get(task_id) == "remaining_normal" else "initial"
        by_scope[scope][category] = by_scope[scope].get(category, 0) + 1
        by_mode[mode][category] = by_mode[mode].get(category, 0) + 1

    pair_rows = _pair_rows(latest, plan=plan)
    pairing_counts = {PAIRING_BOTH: 0, PAIRING_ONE: 0, PAIRING_BOTH_FAILED: 0, PAIRING_PENDING: 0}
    for row in pair_rows:
        pairing_counts[row["bucket"]] += 1
    pairing_by_task: dict[str, dict[str, int]] = {}
    for row in pair_rows:
        bucket_counts = pairing_by_task.setdefault(row["task_id"], {})
        bucket_counts[row["bucket"]] = bucket_counts.get(row["bucket"], 0) + 1
    quality_rows = [row for row in pair_rows if row["bucket"] == PAIRING_BOTH]
    quality_by_task: dict[str, dict[str, int]] = {}
    for row in quality_rows:
        bucket_counts = quality_by_task.setdefault(row["task_id"], {})
        bucket_counts["pairs"] = bucket_counts.get("pairs", 0) + 1
        if row["quality_comparable"]:
            key = row["lexicographic_better"]
            bucket_counts[key] = bucket_counts.get(key, 0) + 1

    # ---- AI 侧：从第二步持久化记录统计（按候选批次去重，不乘 10）----
    attempts_by_batch: dict[str, list[dict]] = {}
    for entry in step2:
        attempts_by_batch.setdefault(entry["candidate_batch_ref"], []).append(entry)
    attempts_total = len(step2)
    usage_known = 0
    usage_unknown = 0
    usage_totals: dict[str, int] = {}
    for entry in step2:
        usage = entry.get("usage")
        if not usage:
            usage_unknown += 1
            continue
        usage_known += 1
        for key, value in usage.items():
            if isinstance(value, int):
                usage_totals[key] = usage_totals.get(key, 0) + value
    failure_categories: dict[str, int] = {}
    for entry in step2:
        category = entry.get("failure_category") or ""
        if category:
            failure_categories[category] = failure_categories.get(category, 0) + 1

    first_legal = 0
    first_calculable = 0
    first_passed = 0
    final_passed = 0
    repaired = 0
    rejected = 0
    not_requested: dict[str, int] = {}
    for task_id, batch in sorted(batches.items()):
        attempts = batch.get("attempts") or []
        if not attempts:
            reason = batch.get("not_requested_reason") or batch.get("degrade_reason") or DEGRADE_NO_PROVIDER
            not_requested[reason] = not_requested.get(reason, 0) + 1
            continue
        first = attempts[0]
        if first.get("status") in ("passed", "calc_failed"):
            first_legal += 1
        if first.get("status") == "passed":
            first_passed += 1
        if first.get("status") == "passed" or (
            first.get("evaluation") or {}
        ).get("formally_passed"):
            first_calculable += 1
        if batch.get("ai_passed"):
            final_passed += 1
        if batch.get("derived_seed_route"):
            repaired += 1
        if first.get("status") == "rejected":
            rejected += 1

    def _timing(values: list[float], fraction: float) -> float | None:
        clean = [value for value in values if value is not None]
        if not clean:
            return None
        ordered = sorted(clean)
        return ordered[min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))]

    search_ms = [
        (record.get("timing") or {}).get("search_ms")
        for record in latest.values()
        if (record.get("timing") or {}).get("search_ms") is not None
    ]
    model_ms = [batch.get("model_generation_ms") for batch in batches.values()]
    calc_ms = [batch.get("candidate_calculation_ms") for batch in batches.values()]
    first_e2e_ms = [batch.get("first_end_to_end_ms") for batch in batches.values()]
    replay_ms = [
        (record.get("timing") or {}).get("replay_ms") for record in latest.values()
    ]
    # 样本数只数**真实测量值**，未知（None）不计入
    model_measured = [value for value in model_ms if value is not None]
    calc_measured = [value for value in calc_ms if value is not None]
    first_e2e_measured = [value for value in first_e2e_ms if value is not None]

    # ---- 来源口径：按**实际传输来源**区分（mock/live/未发出）----
    source_counts = {"mock": 0, "live": 0, "unknown": 0}
    for entry in step2:
        source = str(entry.get("source") or "")
        if source in source_counts:
            source_counts[source] += 1
        else:
            source_counts["unknown"] += 1
    not_sent_tasks = sum(1 for batch in batches.values() if not (batch.get("attempts") or []))
    cost_totals: dict[str, Any] = {}
    for cost_key in (
        "local_reservation_micros",
        "estimated_by_frozen_price_micros",
        "actual_verifiable_micros",
    ):
        values = [(entry.get("cost") or {}).get(cost_key) for entry in step2]
        known = [value for value in values if isinstance(value, int) and not isinstance(value, bool)]
        unknown_count = len(values) - len(known)
        cost_totals[cost_key] = sum(known) if values and not unknown_count else None
        cost_totals[f"{cost_key}_known_subtotal"] = sum(known) if known else None
        cost_totals[f"{cost_key}_unknown_attempts"] = unknown_count
    cost_totals["unit"] = "micro-currency units"
    cost_totals["note"] = "按第二步候选调用记录汇总，不乘 GA 种子；未知字段保持 null，实扣独立于本地账本。"
    if experiment_kind == "realdata_formal":
        notice = (
            "固定 2026-10-31 真实资料正式批次；"
            f"真实传输 {source_counts['live']} 次、隔离替身 {source_counts['mock']} 次、"
            "资料与候选来源以本批冻结及第二步记录为准。"
        )
    elif experiment_kind == "isolated_pipeline_test":
        notice = (
            "隔离正式入口链路测试（非正式结果）；"
            f"本地替身 {source_counts['mock']} 次、真实传输 {source_counts['live']} 次。"
        )
    elif source_counts["live"]:
        notice = (
            "合成资料的**模型接入验证**（含真实模型请求），非正式论文结果；"
            f"真实请求 {source_counts['live']} 次。资料仍是合成数据，不代表真实景点或正式研究。"
        )
    elif source_counts["mock"]:
        notice = (
            "离线流程自检：模型响应来自**本地替身**（mock），非正式论文结果；"
            "资料仍是合成数据，不代表真实景点或正式研究。"
        )
    else:
        notice = (
            "离线流程自检：本批**未发出任何模型请求**（全部阻断或未执行），非正式论文结果；"
            "资料仍是合成数据，不代表真实景点或正式研究。"
        )

    return {
        "label": label,
        "experiment_kind": experiment_kind,
        "group_labels": dict(group_labels or task_defs.GROUP_LABELS),
        "batch_id": batch_id,
        "notice": notice,
        "source_counts": {
            **source_counts,
            "not_sent_tasks": not_sent_tasks,
            "note": "按第二步记录的**实际传输来源**统计：mock=本地替身，live=真实传输，未发出=被阻断；"
            "成功与已发送失败都保留来源。",
        },
        "denominator": {
            "planned_logical_runs": len(planned_keys),
            "main_control_runs": sum(
                1 for key in planned_keys if strata.get(key.split("|")[0]) != "fault"
            ),
            "diagnostic_runs": sum(
                1 for key in planned_keys if strata.get(key.split("|")[0]) == "fault"
            ),
            "recorded_logical_runs": sum(1 for key in planned_keys if key in latest),
            "note": "未执行/中断/异常/正常失败都在分母里；分母按预定逻辑 run 去重；计划与分层来自本批冻结。",
        },
        "by_status": {CATEGORY_LABELS.get(key, key): value for key, value in sorted(by_status.items())},
        "by_scope": {key: {CATEGORY_LABELS.get(k, k): v for k, v in sorted(detail.items())} for key, detail in by_scope.items()},
        "by_mode": {key: {CATEGORY_LABELS.get(k, k): v for k, v in sorted(detail.items())} for key, detail in by_mode.items()},
        "by_task": {key: {CATEGORY_LABELS.get(k, k): v for k, v in sorted(detail.items())} for key, detail in sorted(by_task.items())},
        "pairing": {
            **pairing_counts,
            "by_task": pairing_by_task,
            "note": (
                "双成功/单边成功/双败/尚未完成分别报告（全量、按任务都给）；"
                "质量只对**双成功且质量已知**的配对按词典序比较"
                "（兴趣分最大 → 计划景点数最大 → 交通秒数最小）；未知质量不补 0、不参与优劣。"
            ),
        },
        "quality_on_both_succeeded": {
            "compared_pairs": sum(1 for row in quality_rows if row["quality_comparable"]),
            "B_better": sum(1 for row in quality_rows if row["lexicographic_better"] == "B"),
            "A_better": sum(1 for row in quality_rows if row["lexicographic_better"] == "A"),
            "equal": sum(1 for row in quality_rows if row["lexicographic_better"] == "equal"),
            "unknown_quality": sum(1 for row in quality_rows if not row["quality_comparable"]),
            "by_task": quality_by_task,
            "pairs": quality_rows,  # 全量明细，不截断
        },
        "ai_evaluation": {
            "task_level_denominator": len(batches),
            "attempt_level_denominator": attempts_total,
            "attempts_by_batch": {key: len(value) for key, value in sorted(attempts_by_batch.items())},
            "first_candidate_legal": first_legal,
            "first_candidate_calculable": first_calculable,
            "first_candidate_formally_passed": first_passed,
            "final_passed_after_feedback": final_passed,
            "repaired_tasks": repaired,
            "rejected_first_candidate_tasks": rejected,
            "original_failure_categories": failure_categories,
            "not_requested_reasons": not_requested,
            "usage_known_attempts": usage_known,
            "usage_unknown_attempts": usage_unknown,
            "usage_totals": usage_totals or None,
            "usage_note": "逐次 usage 完整保留在第二步记录里；汇总只对**已知值**求和，未知不计入也不填 0",
            "note": (
                "统计来自第二步持久化记录（按候选批次去重），**不从 10 个种子的 GA 行加总**；"
                "GA 通过不得倒推 AI 通过。"
            ),
        },
        "model": {
            "task_level_batches": len(batches),
            "cost": cost_totals,
            "degraded_tasks": sum(1 for batch in batches.values() if batch.get("inject_kind") == INJECT_NONE),
            "degrade_reasons": {
                reason: sum(1 for batch in batches.values() if batch.get("degrade_reason") == reason)
                for reason in sorted(
                    {batch.get("degrade_reason") for batch in batches.values() if batch.get("degrade_reason")}
                )
            },
        },
        "timing": {
            "search_ms_p50": _timing(search_ms, 0.5),
            "search_ms_samples": len(search_ms),
            "model_generation_ms_p50": _timing(model_ms, 0.5),
            "candidate_calculation_ms_p50": _timing(calc_ms, 0.5),
            "model_timing_samples": len(model_measured),
            "candidate_timing_samples": len(calc_measured),
            "first_end_to_end_ms_p50": _timing(first_e2e_ms, 0.5),
            "first_end_to_end_samples": len(first_e2e_measured),
            "replay_ms": None,
            "replay_note": REPLAY_NOT_MEASURED,
            "replay_values_seen": sorted({value for value in replay_ms if value is not None}),
            "note": (
                "搜索耗时来自搜索本身（每次运行）；模型生成与候选核算按**任务批次**统计（不重复当 100 次独立测量）；"
                "首次端到端按任务从候选请求开始到首个 GA 结果结束；未执行独立重放 → null + 原因"
            ),
        },
    }


CSV_COLUMNS = (
    "run_key",
    "task_id",
    "stratum",
    "group",
    "arm_id",
    "group_label",
    "candidate_source",
    "seed",
    "attempt",
    "kind",
    "status",
    "category",
    "fault_injected",
    "injected",
    "injection_kind",
    "candidate_batch_ref",
    "candidate_ai_passed",
    "quality_interest_score",
    "quality_planned_count",
    "quality_drive_seconds",
    "search_ms",
    "replay_ms",
    "stop_reason",
)


def write_csv(records: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        for record in records:
            quality = record.get("quality") or {}
            writer.writerow(
                [
                    record.get("run_key"),
                    record.get("task_id"),
                    record.get("stratum"),
                    record.get("group"),
                    record.get("arm_id"),
                    record.get("group_label"),
                    record.get("candidate_source"),
                    record.get("seed"),
                    record.get("attempt"),
                    record.get("kind"),
                    record.get("status"),
                    categorize(record),
                    record.get("fault_injected"),
                    record.get("injected"),
                    record.get("injection_kind"),
                    record.get("candidate_batch_ref"),
                    record.get("candidate_ai_passed"),
                    quality.get("interest_score"),
                    quality.get("planned_count"),
                    quality.get("drive_seconds"),
                    (record.get("timing") or {}).get("search_ms"),
                    (record.get("timing") or {}).get("replay_ms"),
                    record.get("stop_reason"),
                ]
            )


def render_report(summary: dict) -> str:
    lines = [
        f"# {summary.get('report_title', '正式实验流程报告')}（{summary['label']}）",
        "",
        f"> {summary['notice']}",
        "",
        f"- 批次：`{summary['batch_id']}`",
        f"- 计划逻辑运行：**{summary['denominator']['planned_logical_runs']}**"
        f"（正常整体 160 + 故障诊断 40）",
        f"- 已记录逻辑运行：{summary['denominator']['recorded_logical_runs']}",
        f"- 来源口径：mock {summary['source_counts']['mock']} 次、"
        f"live {summary['source_counts']['live']} 次、未发出任务 {summary['source_counts']['not_sent_tasks']} 个",
        "- 实验组：" + "；".join(
            f"{('A' if group == task_defs.GROUP_RANDOM else 'B')}组 {label}"
            for group, label in summary.get("group_labels", {}).items()
        ),
        "",
        "## 一、按状态（未执行/中断/异常也计入分母）",
        "",
        "| 状态 | 次数 |",
        "| --- | --- |",
    ]
    for label, count in summary["by_status"].items():
        lines.append(f"| {label} | {count} |")
    lines += ["", "## 二、正常整体 / 故障诊断 与 初始 / 剩余", "", "| 范围 | 明细 |", "| --- | --- |"]
    for scope, detail in sorted(summary["by_scope"].items()):
        text = "、".join(f"{k} {v}" for k, v in detail.items())
        lines.append(f"| {scope} | {text} |")
    for mode, detail in sorted(summary["by_mode"].items()):
        text = "、".join(f"{k} {v}" for k, v in detail.items())
        lines.append(f"| {mode} | {text} |")
    lines += ["", "## 三、配对（全量与按任务）", "", "| 配对 | 对数 |", "| --- | --- |"]
    pairing = summary["pairing"]
    lines.append(f"| 双成功 | {pairing[PAIRING_BOTH]} |")
    lines.append(f"| 单边成功 | {pairing[PAIRING_ONE]} |")
    lines.append(f"| 双败 | {pairing[PAIRING_BOTH_FAILED]} |")
    lines.append(f"| 尚未完成 | {pairing[PAIRING_PENDING]} |")
    lines += ["", "| 任务 | 双成功 | 单边 | 双败 | 尚未完成 |", "| --- | --- | --- | --- | --- |"]
    for task_id, counts in sorted(pairing["by_task"].items()):
        lines.append(
            f"| {task_id} | {counts.get(PAIRING_BOTH, 0)} | {counts.get(PAIRING_ONE, 0)} |"
            f" {counts.get(PAIRING_BOTH_FAILED, 0)} | {counts.get(PAIRING_PENDING, 0)} |"
        )
    lines += [
        "",
        f"> {pairing['note']}",
        "",
        "## 四、质量（只在双成功且质量已知的配对上按词典序）",
        "",
        f"- 参与比较：**{summary['quality_on_both_succeeded']['compared_pairs']}**；"
        f"B 更优 {summary['quality_on_both_succeeded']['B_better']}、"
        f"A 更优 {summary['quality_on_both_succeeded']['A_better']}、"
        f"完全相等 {summary['quality_on_both_succeeded']['equal']}、"
        f"质量未知不计入 {summary['quality_on_both_succeeded']['unknown_quality']}",
        "",
        "| 任务 | 可比配对 | B 更优 | A 更优 | 相等 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for task_id, counts in sorted(summary["quality_on_both_succeeded"]["by_task"].items()):
        lines.append(
            f"| {task_id} | {counts.get('pairs', 0)} | {counts.get('B', 0)} |"
            f" {counts.get('A', 0)} | {counts.get('equal', 0)} |"
        )
    lines += [
        "",
        "> 质量明细全量保存在 `汇总.json` 的 `quality_on_both_succeeded.pairs`（不截断）。",
        "",
        "## 五、计时（各段只记真实测量）",
        "",
        "| 段 | p50（ms） | 样本数 |",
        "| --- | --- | --- |",
        f"| 搜索（每次运行） | {summary['timing']['search_ms_p50']} | {summary['timing']['search_ms_samples']} |",
        f"| 模型生成（任务批次） | {summary['timing']['model_generation_ms_p50']} | {summary['timing']['model_timing_samples']} |",
        f"| 候选核算（任务批次） | {summary['timing']['candidate_calculation_ms_p50']} | {summary['timing']['candidate_timing_samples']} |",
        f"| 首次端到端（任务） | {summary['timing']['first_end_to_end_ms_p50']} | {summary['timing']['first_end_to_end_samples']} |",
        f"| 重放 | {summary['timing']['replay_ms']} | — |",
        "",
        f"> {summary['timing']['note']}",
        "",
        "## 六、AI 侧（来自第二步持久化记录，不乘 10）",
        "",
        f"- 任务级分母：{summary['ai_evaluation']['task_level_denominator']}；"
        f"尝试级分母：{summary['ai_evaluation']['attempt_level_denominator']}",
        f"- 首份合法 {summary['ai_evaluation']['first_candidate_legal']}、"
        f"首份可核算 {summary['ai_evaluation']['first_candidate_calculable']}、"
        f"首份正式通过 {summary['ai_evaluation']['first_candidate_formally_passed']}；"
        f"反馈后最终通过 {summary['ai_evaluation']['final_passed_after_feedback']}",
        f"- 被修复 {summary['ai_evaluation']['repaired_tasks']}、"
        f"首份被拒绝 {summary['ai_evaluation']['rejected_first_candidate_tasks']}",
        f"- 原始失败类别：{json.dumps(summary['ai_evaluation']['original_failure_categories'], ensure_ascii=False)}",
        f"- 未请求原因：{json.dumps(summary['ai_evaluation']['not_requested_reasons'], ensure_ascii=False)}",
        f"- usage：已知 {summary['ai_evaluation']['usage_known_attempts']} 次、未知 {summary['ai_evaluation']['usage_unknown_attempts']} 次；"
        f"已知合计 {json.dumps(summary['ai_evaluation']['usage_totals'], ensure_ascii=False)}",
        f"- {summary['ai_evaluation']['note']}",
        f"- 费用三分字段：{json.dumps(summary['model']['cost'], ensure_ascii=False)}",
        f"- 费用口径：{summary['model']['cost']['note']}",
        "",
        "## 七、口径提醒",
        "",
        "- 本报告的资料类型与请求来源按 `experiment_kind`、`notice` 和第二步记录为准；"
        "mock 表示本地替身，live 表示真实传输，不互相冒称。",
        "- 「预算内未发现可行解」不等于全局无解；故障任务是**人工注入**，不用于真实路网推荐效果主张。",
        "- 未执行/中断/异常/正常失败都保留在分母里；正常失败与终态超时**不重跑**，异常/中断重试且保留旧尝试。",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 8. 自检入口（含续跑）
# --------------------------------------------------------------------------- #


def _load_candidate_batches(batch_dir: Path, *, missing_ok: bool = False, recover: bool = False) -> dict:
    path = batch_dir / CANDIDATE_BATCH_NAME
    if not path.exists() and not (recover and any((batch_dir / "候选任务记录").glob("*.json"))):
        if missing_ok:
            return {}
        raise FormalDependencyError(f"缺少候选批次记录，无法续跑：{path}")
    try:
        if not path.exists():
            raise ValueError("候选汇总尚未完成原子替换")
        result = json.loads(path.read_text(encoding="utf8"))
        if not isinstance(result, dict):
            raise ValueError("候选汇总必须是对象")
        if recover:
            result.update(_load_saved_candidate_tasks(batch_dir, read_step1(batch_dir)["batch_id"]))
        return result
    except (ValueError, UnicodeError) as exc:
        if not recover:
            raise FormalDependencyError("候选汇总损坏；请通过 run/resume 使用第二步记录恢复。") from exc
        # 保留损坏现场；恢复失败时原文件也不改动。
        if path.exists():
            evidence = path.with_name(f"{path.name}.interrupted-{uuid.uuid4().hex}.bin")
            with evidence.open("xb") as handle:
                handle.write(path.read_bytes())
        step1 = read_step1(batch_dir)
        records = read_step2(batch_dir)
        recovered = _load_saved_candidate_tasks(batch_dir, step1["batch_id"])
        stage = step1["prompt"]["stage"]
        for task_id, binding in bindings_from_freeze(step1).items():
            if task_id in recovered:
                continue
            ref = f"{step1['batch_id']}:{task_id}"
            if not any(row.get("task_id") == task_id and row.get("stage") == stage
                       and row.get("candidate_batch_ref") == ref for row in records):
                continue
            row = evaluate_candidates(
                binding=binding, provider=None, batch_dir=batch_dir,
                candidate_batch_ref=ref, prompt_stage=stage,
                requested_model=step1["model_request"]["requested_model"],
                generation_params=step1["model_request"]["generation_params"],
                frozen_prompt=step1["prompt"], record_label=step1["label"], recovery_only=True,
            )
            route, kind, note = injection_route_for(row)
            row.update(inject_kind=kind, inject_note=note, injection_route=route,
                       ai_degraded=kind == INJECT_NONE,
                       degrade_reason=(DEGRADE_PROVIDER_ERROR if row.get("provider_error")
                                       else DEGRADE_CANDIDATE_REJECTED) if kind == INJECT_NONE else None,
                       candidate_source_method="model_candidate_initialization",
                       first_end_to_end_ms=None,
                       first_end_to_end_note="从第二步恢复，无法重建同进程端到端耗时")
            recovered[task_id] = row
        if not recovered:
            raise FormalDependencyError("候选汇总损坏且缺少必要的第二步记录；拒绝当作新批次重发请求。") from exc
        return recovered


def _load_saved_candidate_tasks(batch_dir: Path, batch_id: str) -> dict:
    recovered = {}
    for path in sorted((batch_dir / "候选任务记录").glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf8"))
            if row.get("candidate_batch_ref") != f"{batch_id}:{path.stem}":
                raise ValueError("候选任务身份不符")
            recovered[path.stem] = row
        except (ValueError, AttributeError, UnicodeError) as exc:
            raise FormalDependencyError(f"候选任务记录损坏：{path}；拒绝重发请求。") from exc
    return recovered


def _save_candidate_batches(batch_dir: Path, candidates: dict) -> None:
    # 每任务终态先保存，包含未发送阻断；第二步只有已发送尝试，不能推断阻断原因。
    for task_id, row in candidates.items():
        path = batch_dir / "候选任务记录" / f"{task_id}.json"
        path.parent.mkdir(exist_ok=True)
        _atomic_candidate_json(path, row)
    _atomic_candidate_json(batch_dir / CANDIDATE_BATCH_NAME, candidates)


def _atomic_candidate_json(path: Path, value: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent,
                                         prefix="candidate-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _check_resume_consistency(
    step1: dict,
    *,
    provider_kind: str,
    request_model: str | None,
    generation_params: dict | None,
    prompt_stage: str | None,
) -> None:
    """续跑一致性：显式传入的请求侧配置与冻结值不一致就拒绝混用。"""

    frozen = step1.get("model_request") or {}
    frozen_prompt = step1.get("prompt") or {}
    if provider_kind and frozen.get("provider_kind") and frozen["provider_kind"] != provider_kind:
        raise FormalDependencyError(
            f"续跑拒绝混用：冻结的候选来源是 {frozen['provider_kind']}，本次是 {provider_kind}。"
        )
    if request_model is not None and frozen.get("requested_model") != request_model:
        raise FormalDependencyError(
            f"续跑拒绝混用：冻结的请求 model 是 {frozen.get('requested_model')}，本次是 {request_model}。"
        )
    if generation_params is not None and dict(frozen.get("generation_params") or {}) != dict(
        generation_params
    ):
        raise FormalDependencyError("续跑拒绝混用：生成参数与冻结值不一致。")
    if prompt_stage is not None and frozen_prompt.get("stage") != prompt_stage:
        raise FormalDependencyError(
            f"续跑拒绝混用：冻结的提示阶段是 {frozen_prompt.get('stage')}，本次是 {prompt_stage}。"
        )


PUBLIC_CONFIG_FIELDS = (
    "model_id", "base_url", "connect_timeout", "total_timeout", "max_response_bytes",
    "max_output_tokens", "max_input_bytes",
)
PUBLIC_PRICE_FIELDS = (
    "version", "source_date", "input_micros_per_million",
    "cached_input_micros_per_million", "output_micros_per_million",
)
FIXED_CLIENT_POLICY = {
    "thinking": {"type": "disabled"}, "stream": False,
    "response_format": {"type": "json_object"}, "reasoning_effort": "none",
    "implicit_retries": 0,
}


def _public_config_values(config, price) -> dict:
    return {
        **{key: getattr(config, key) for key in PUBLIC_CONFIG_FIELDS},
        "price_table": {key: getattr(price, key) for key in PUBLIC_PRICE_FIELDS},
    }


def _read_public_request_config(path: Path) -> dict:
    """只接受本批必要公开字段；不调用load_config，不读取Key。"""
    from aiadapter.config import AiConfig, PriceTable
    from urllib.parse import urlparse

    try:
        raw = json.loads(Path(path).read_text(encoding="utf8"))
        expected = set(PUBLIC_CONFIG_FIELDS) | {"price_table", "reviewed_on"}
        if not isinstance(raw, dict) or set(raw) != expected:
            raise ValueError("公开配置字段不符，禁止凭据及整份服务配置")
        price = raw["price_table"]
        if not isinstance(price, dict) or set(price) != set(PUBLIC_PRICE_FIELDS):
            raise ValueError("公开价表字段不符")
        for key in ("version", "source_date"):
            if not isinstance(price[key], str) or not price[key]:
                raise ValueError("价表版本及来源日期不能为空")
        for key in PUBLIC_PRICE_FIELDS[2:]:
            if type(price[key]) is not int or price[key] < 0:
                raise ValueError("价表数值必须是非负整数")
        for key in ("max_response_bytes", "max_output_tokens", "max_input_bytes"):
            if type(raw[key]) is not int or raw[key] <= 0:
                raise ValueError("请求上界必须是正整数")
        for key in ("connect_timeout", "total_timeout"):
            if type(raw[key]) not in (int, float):
                raise ValueError("超时必须是数字")
        for key in ("model_id", "base_url", "reviewed_on"):
            if not isinstance(raw[key], str) or not raw[key]:
                raise ValueError("公开配置文本字段不能为空")
        endpoint = urlparse(raw["base_url"])
        if endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
            raise ValueError("公开endpoint不得包含凭据或查询参数")
        table = PriceTable(**price)
        config = AiConfig(**{key: raw[key] for key in PUBLIC_CONFIG_FIELDS}, price_table=table)
        if not table.configured:
            raise ValueError("价表未配置")
        return {**_public_config_values(config, table), "reviewed_on": raw["reviewed_on"]}
    except (OSError, ValueError, TypeError) as exc:
        # 不回显输入值，避免误传secret文件时在异常里输出凭据。
        raise FormalDependencyError("公开请求配置无效：只允许规定的非秘密字段、有效价表与请求限制。") from None


def _check_public_request_config(provider, frozen: dict) -> None:
    config = getattr(provider, "config", None)
    if config is None:
        raise FormalDependencyError("provider缺少可核对的公开请求配置；未预留预算或发送请求。")
    price = getattr(provider, "price", None)
    if price is None or not price.configured:
        from planning.ai_budget import price_table_from_budget
        _, budget = provider._budget()
        price = price_table_from_budget(budget)
    expected = {key: frozen[key] for key in (*PUBLIC_CONFIG_FIELDS, "price_table")}
    actual = _public_config_values(config, price)
    client_config = getattr(getattr(provider, "client", None), "config", config)
    if actual != expected or _public_config_values(client_config, price) != expected:
        raise FormalDependencyError("实际生效价表/请求设置与请求前冻结不同；未预留预算或发送请求。")


def register_real_batch(
    *,
    preparation_dir: Path,
    out_root: Path | None = None,
    request_model: str,
    generation_params: dict | None = None,
    public_request_config: Path | None = None,
    isolated_test: bool = False,
    provider_kind: str | None = None,
    batch_id: str | None = None,
) -> dict:
    """从已审核 v9.1 TaskBinding 注册一个正式请求前批次；不构造 provider、不读 Key。"""

    from . import realdata_taskprep_v9

    preparation_dir = Path(preparation_dir).resolve()
    task_rows, binding_map, prep_manifest = realdata_taskprep_v9.load_preparation_package(preparation_dir)
    preflight_path = preparation_dir / "unified-calculation-preflight.json"
    preflight = json.loads(preflight_path.read_text(encoding="utf8"))
    if prep_manifest.get("preparation_revision") != "v9.1":
        raise FormalDependencyError("只接受独立修订后的 v9.1 任务包；旧 v9 包保持历史，不可直接注册。")
    if prep_manifest.get("source_dataset", {}).get("key") != "REAL-DS-CS/2026-10-31.7.1-review":
        raise FormalDependencyError("任务包数据集版本与已验收 v7.1 不匹配。")
    if prep_manifest.get("source_dataset", {}).get("applicable_date") != "2026-10-31":
        raise FormalDependencyError("正式任务场景固定为 2026-10-31，不接受换日重编。")
    if prep_manifest.get("selected_member_count") != 20 or len(binding_map) != 10:
        raise FormalDependencyError("v9.1 必须绑定已审核的 20 个不同成员、起点和原 T01—T10。")
    if not preflight.get("all_expectations_match") or preflight.get("task_count") != 10:
        raise FormalDependencyError("v9.1 的 8 正常参考核算与 2 故障诊断预检未全部通过。")
    task_ids = [row["task_binding"]["task_id"] for row in task_rows]
    if len(set(task_ids)) != 10 or set(task_ids) != set(binding_map):
        raise FormalDependencyError("v9.1 T01—T10 绑定不完整或有重复。")
    selected_codes = {
        node.node_id
        for binding in binding_map.values()
        for node in binding.search_input.nodes
        if node.node_id.startswith("CS-REAL-")
    }
    if "CS-REAL-29" in selected_codes or "CS-REAL-31" in selected_codes:
        raise FormalDependencyError("自驾不支持的 29 或重复身份 31 不得进入正式任务。")
    if list(task_defs.SEEDS) != list(prep_manifest["task_plan"]["seeds"]):
        raise FormalDependencyError("任务包种子与既定 10 个固定种子不一致。")
    if task_defs.PARAMS.as_dict() != prep_manifest["task_plan"]["search_params"]:
        raise FormalDependencyError("任务包GA参数与正式方案默认参数不一致。")
    t01 = binding_map.get("T01-initial-baseline")
    if t01 is None or "CS-REAL-08" not in t01.spec.must_visit or "长沙市靖港古镇景区" not in t01.spec.title:
        raise FormalDependencyError("T01 必须按 v9.1 修订为长沙市靖港古镇景区（CS-REAL-08）。")

    if not request_model or not request_model.strip():
        raise FormalDependencyError("注册必须显式提供请求侧模型标识；register 不读取当前服务配置。")
    params = dict(generation_params or {"temperature": 0, "max_tokens": 1024})
    if set(params) != {"temperature", "max_tokens"}:
        raise FormalDependencyError("正式请求参数只允许显式冻结 temperature 与 max_tokens。")
    selected_provider_kind = provider_kind or (
        ScriptedProvider.kind if isolated_test else RealAdapterProvider.kind
    )
    if not isolated_test and selected_provider_kind != RealAdapterProvider.kind:
        raise FormalDependencyError("正式注册只能选择真实 RealAdapterProvider；脚本替身仅限隔离测试。")

    public_settings = _read_public_request_config(public_request_config) if public_request_config is not None else None
    if not isolated_test:
        if public_settings is None:
            raise FormalDependencyError("正式注册必须提供公开请求配置JSON（--public-request-config）。")
        if params != {"temperature": 0, "max_tokens": 1024}:
            raise FormalDependencyError("正式实验固定temperature=0、max_tokens=1024。")
    if public_settings is not None and (
        public_settings["model_id"] != request_model or params["max_tokens"] > public_settings["max_output_tokens"]
    ):
        raise FormalDependencyError("公开请求配置的model/输出上界与冻结生成参数不一致。")

    batch_id = batch_id or new_batch_id("formal-isolated-test" if isolated_test else "realdata-formal")
    root = Path(out_root) if out_root else (Path(tempfile.gettempdir()) if isolated_test else REALDATA_FORMAL_ROOT)
    batch_dir = root / batch_id
    try:
        batch_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise FormalDependencyError(f"正式批次目录已存在，拒绝覆盖：{batch_dir}") from None

    source_snapshot = _copy_formal_snapshot(batch_dir, preparation_dir)
    manifest_path = batch_dir / SOURCE_SNAPSHOT_MANIFEST
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(source_snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf8")

    label = FORMAL_TEST_LABEL if isolated_test else FORMAL_REAL_LABEL
    group_definitions = {
        task_defs.GROUP_RANDOM: {
            "arm_id": "A",
            "label": FORMAL_GROUP_LABELS[task_defs.GROUP_RANDOM],
            "candidate_source": "none",
        },
        task_defs.GROUP_FIXTURE: {
            "arm_id": "B",
            "label": FORMAL_GROUP_LABELS[task_defs.GROUP_FIXTURE],
            "candidate_source": "model_candidate_initialization",
        },
    }
    step1 = create_freeze(
        batch_dir,
        batch_id=batch_id,
        prompt_stage=CANDIDATE_STAGE,
        request_model=request_model,
        generation_params=params,
        provider_kind=selected_provider_kind,
        bindings=tuple(binding_map[task_id] for task_id in task_ids),
        extra_rules={
            "experiment_registration": True,
            "planned_logical_runs": 200,
            "main_control_runs": 160,
            "diagnostic_runs": 40,
            "task_strata": {
                row["task_binding"]["task_id"]: row["task_binding"]["stratum"] for row in task_rows
            },
            "source_dataset_key": prep_manifest["source_dataset"]["key"],
            "applicable_date": "2026-10-31",
            "source_planning_ready": False,
            "selected_real_members": 20,
            "excluded_identities": {"CS-REAL-29": "self-drive unsupported", "CS-REAL-31": "duplicate of CS-REAL-04"},
            "candidate_batch_policy": "one model candidate batch per task; A does not inject; B injects only the saved task batch",
            "planned_provider_kind": selected_provider_kind,
            "registration_mode": "isolated_test" if isolated_test else "formal_realdata",
        },
        experiment_kind="isolated_pipeline_test" if isolated_test else "realdata_formal",
        experiment_label=label,
        group_labels=FORMAL_GROUP_LABELS,
        group_definitions=group_definitions,
        source_snapshot=source_snapshot,
        environment=_existing_environment_versions(),
        request_policy={
            "public_request_config": public_settings,
            "fixed_client_policy": FIXED_CLIENT_POLICY,
            "candidate_batches_per_task": 1,
            "max_feedback_attempts": MAX_FEEDBACK_ROUNDS,
            "stop_after_pass": True,
            "usage_reused_per_seed": True,
            "actual_provider_charge": None,
            "actual_provider_charge_note": "仅供应商可核实值可填写；本地保留/估算分开记录，未知保持 null。",
        },
    )
    _write_registered_step1_copy(batch_dir)
    if not verify_formal_snapshot(batch_dir)["all_files_identical"]:
        raise FormalDependencyError("注册后源码/资料直接比较未通过。")
    return {
        "batch_id": batch_id,
        "batch_dir": str(batch_dir),
        "label": label,
        "registration_status": "registered_request_not_started",
        "provider_kind": selected_provider_kind,
        "requested_model": request_model,
        "generation_params": params,
        "planned_logical_runs": 200,
        "normal_runs": 160,
        "fault_runs": 40,
        "source_files_copied": source_snapshot["file_count"],
        "source_comparison": "identical",
        "model_requests": 0,
        "budget_reserved": False,
    }


def inspect_formal_batch(batch_dir: Path) -> dict:
    """只读检查正式批次及副本；不加载模型配置/Key，也不占用预算。"""

    batch_dir = Path(batch_dir)
    comparison = verify_formal_snapshot(batch_dir)
    step1 = read_step1(batch_dir)
    candidates = _load_candidate_batches(batch_dir, missing_ok=True)
    step2 = read_step2(batch_dir)
    records = read_records(batch_dir / RUNS_NAME)
    planned = plan_runs_from_step1(step1)
    return {
        "batch_id": step1["batch_id"],
        "batch_dir": str(batch_dir),
        "label": step1.get("label"),
        "experiment_kind": (step1.get("experiment") or {}).get("kind"),
        "requested_model": (step1.get("model_request") or {}).get("requested_model"),
        "generation_params": dict((step1.get("model_request") or {}).get("generation_params") or {}),
        "provider_kind": (step1.get("model_request") or {}).get("provider_kind"),
        "request_policy": step1.get("request_policy", {}),
        "group_labels": dict((step1.get("rules") or {}).get("groups") or {}),
        "source_comparison": comparison,
        "candidate_tasks_saved": len(candidates),
        "candidate_tasks_pending": [row["task_id"] for row in step1["inputs"] if row["task_id"] not in candidates],
        "candidate_attempt_records": len(step2),
        "logical_run_records": len(records),
        "planned_logical_runs": len(planned),
        "model_requests": len(step2),
        "formal_runs_started": bool(records),
        "registration_status": "running_or_partial" if records else "registered_request_not_started",
        "notice": "inspect 不读取 Key、不加载实时价表、不创建 provider、不占预算。",
    }


def run_registered_batch(
    batch_dir: Path,
    *,
    provider_factory: Callable | None = None,
    limit: int | None = None,
    allow_isolated_test: bool = False,
    search: Callable | None = None,
) -> dict:
    """只运行已注册批次；先校验完整副本，再且仅在候选缺失时构造 provider。"""

    batch_dir = Path(batch_dir)
    comparison = verify_formal_snapshot(batch_dir)
    step1 = read_step1(batch_dir)
    experiment_kind = (step1.get("experiment") or {}).get("kind")
    if experiment_kind == "isolated_pipeline_test" and not allow_isolated_test:
        raise FormalDependencyError("隔离测试批次不能由正式 CLI 当作真实批次运行。")
    if experiment_kind not in {"realdata_formal", "isolated_pipeline_test"}:
        raise FormalDependencyError("该目录不是 v10 真实任务正式注册批次。")

    public_settings = (step1.get("request_policy") or {}).get("public_request_config")
    if experiment_kind == "realdata_formal" and not public_settings:
        raise FormalDependencyError("正式批次缺少完整公开请求配置冻结；需重新注册，不改写旧第一步。")
    candidates = _load_candidate_batches(batch_dir, missing_ok=True, recover=True)
    pending = [row["task_id"] for row in step1["inputs"] if row["task_id"] not in candidates]
    provider = None
    if pending:
        factory = provider_factory or real_provider_from_config
        provider = factory()  # 仅在显式 run/resume 阶段且存在未保存候选时读取服务端配置
        expected_kind = (step1.get("model_request") or {}).get("provider_kind")
        if expected_kind and getattr(provider, "kind", None) != expected_kind:
            raise FormalDependencyError(
                f"候选提供者与请求前冻结不一致：冻结 {expected_kind}，当前 {getattr(provider, 'kind', None)}。"
            )
        provider_model = getattr(getattr(provider, "config", None), "model_id", None)
        requested_model = (step1.get("model_request") or {}).get("requested_model")
        if provider_model and provider_model != requested_model:
            raise FormalDependencyError("当前服务配置模型与请求前冻结的 model 不同；未发送请求。")
        if public_settings is not None:
            _check_public_request_config(provider, public_settings)

    result = self_check(
        resume=batch_dir,
        provider=provider,
        limit=limit,
        search=search,
    )
    result["source_comparison"] = comparison
    result["report_path"] = str(
        batch_dir
        / (
            FORMAL_REPORT_NAME
            if experiment_kind == "realdata_formal"
            else PIPELINE_TEST_REPORT_NAME
            if experiment_kind == "isolated_pipeline_test"
            else REPORT_NAME
        )
    )
    return result


def self_check(
    *,
    out_root: Path | None = None,
    limit: int | None = None,
    provider: ModelResponseProvider | None = None,
    prompt_stage: str | None = None,
    request_model: str | None = None,
    generation_params: dict | None = None,
    interrupt_after: int | None = None,
    fail_runs: Sequence[str] = (),
    resume: Path | str | None = None,
    input_overrides: dict[str, Any] | None = None,
    search: Callable | None = None,
) -> dict:
    """跑一次离线流程自检（或**续跑**已有批次）并落盘 JSON/CSV/Markdown。

    - 计划（任务/组别/种子）、GA 参数、提示内容、请求 model 与生成参数**全部取自本批冻结**；
    - 续跑复用已持久化候选（不再请求模型），显式传入的请求侧配置必须与冻结一致；
    - 首次端到端只在**同一进程**内测量，续跑不跨进程相减、不覆盖已有测量。
    """

    resuming = resume is not None
    record_label = SELF_CHECK_LABEL
    experiment_kind = "offline_selfcheck"
    group_labels = dict(task_defs.GROUP_LABELS)
    group_definitions: dict[str, dict] = {}

    if resuming:
        batch_dir = Path(resume)
        if input_overrides:
            raise FormalDependencyError("续跑拒绝混用：不接受输入覆盖，必须使用冻结快照。")
        step1 = read_step1(batch_dir)
        batch_id = step1["batch_id"]
        _check_resume_consistency(
            step1,
            provider_kind=getattr(provider, "kind", "") if provider is not None else "",
            request_model=request_model,
            generation_params=generation_params,
            prompt_stage=prompt_stage,
        )
        experiment_kind = (step1.get("experiment") or {}).get("kind", "offline_selfcheck")
        record_label = step1.get("label", SELF_CHECK_LABEL)
        group_labels = dict((step1.get("rules") or {}).get("groups") or task_defs.GROUP_LABELS)
        group_definitions = dict((step1.get("rules") or {}).get("group_definitions") or {})
        candidates = _load_candidate_batches(
            batch_dir,
            missing_ok=experiment_kind in {"realdata_formal", "isolated_pipeline_test"},
            recover=True,
        )
        bindings = bindings_from_freeze(step1)
        request_model = (step1.get("model_request") or {}).get("requested_model")
        generation_params = dict((step1.get("model_request") or {}).get("generation_params") or {})
        prompt_stage = (step1.get("prompt") or {}).get("stage") or CANDIDATE_STAGE
        frozen_prompt = dict(step1.get("prompt") or {})
        params = params_from_step1(step1)
        plan = plan_runs_from_step1(step1)
        strata = stratum_map_from_step1(step1)
        missing_candidate_tasks = [task_id for task_id in bindings if task_id not in candidates]
        if missing_candidate_tasks and experiment_kind in {"realdata_formal", "isolated_pipeline_test"}:
            if provider is None:
                raise FormalDependencyError(
                    "正式批次尚有未保存候选，需在显式 run/resume 阶段选择已冻结的 provider；"
                    "已保存候选不会重发。"
                )
            for task_id, binding in bindings.items():
                if task_id in candidates:
                    continue
                ref = f"{batch_id}:{task_id}"
                result = evaluate_candidates(
                    binding=binding,
                    provider=provider,
                    batch_dir=batch_dir,
                    candidate_batch_ref=ref,
                    prompt_stage=prompt_stage,
                    requested_model=request_model,
                    generation_params=generation_params,
                    frozen_prompt=frozen_prompt,
                    record_label=record_label,
                )
                route, kind, note = injection_route_for(result)
                result["inject_kind"] = kind
                result["inject_note"] = note
                result["injection_route"] = route
                result["ai_degraded"] = kind == INJECT_NONE
                result["degrade_reason"] = (
                    None
                    if not result["ai_degraded"]
                    else (
                        result.get("not_requested_reason")
                        or (DEGRADE_PROVIDER_ERROR if result.get("provider_error") else DEGRADE_CANDIDATE_REJECTED)
                    )
                )
                result["candidate_source_method"] = group_definitions.get(
                    task_defs.GROUP_FIXTURE, {}
                ).get("candidate_source", "model_candidate_initialization")
                result["first_end_to_end_ms"] = None
                result["first_end_to_end_note"] = "待该任务首次 GA 运行后记录同进程端到端耗时"
                candidates[task_id] = result
                _save_candidate_batches(batch_dir, candidates)
        provider = None  # 已保存/处理完候选后，续跑只执行尚未终态的 GA 逻辑运行
    else:
        batch_id = new_batch_id()
        root = out_root or SELF_CHECK_ROOT
        batch_dir = root / batch_id
        batch_dir.mkdir(parents=True, exist_ok=False)
        prompt_stage = prompt_stage or CANDIDATE_STAGE
        # 请求 model：显式给定就用它；否则取**提供者配置**的 model（真实适配不得被脚本默认值顶掉）
        configured_model = getattr(getattr(provider, "config", None), "model_id", None)
        request_model = request_model or configured_model or "scripted-local-model"
        generation_params = dict(generation_params or {"temperature": 0, "max_tokens": 1024})
        bindings_list = task_bindings(input_overrides=input_overrides)
        bindings = {row.task_id: row for row in bindings_list}
        provider = provider or ScriptedProvider(default_scripts())
        step1 = create_freeze(
            batch_dir,
            batch_id=batch_id,
            prompt_stage=prompt_stage,
            request_model=request_model,
            generation_params=generation_params,
            provider_kind=getattr(provider, "kind", "unknown"),
            bindings=bindings_list,
            extra_rules={"self_check": True, "provider_kind": getattr(provider, "kind", "unknown")},
        )
        frozen_prompt = dict(step1.get("prompt") or {})
        record_label = step1.get("label", SELF_CHECK_LABEL)
        experiment_kind = (step1.get("experiment") or {}).get("kind", "offline_selfcheck")
        group_labels = dict((step1.get("rules") or {}).get("groups") or task_defs.GROUP_LABELS)
        group_definitions = dict((step1.get("rules") or {}).get("group_definitions") or {})
        params = params_from_step1(step1)
        plan = plan_runs_from_step1(step1)
        strata = stratum_map_from_step1(step1)

        candidates = {}
        for binding in bindings.values():
            ref = f"{batch_id}:{binding.task_id}"
            result = evaluate_candidates(
                binding=binding,
                provider=provider,
                batch_dir=batch_dir,
                candidate_batch_ref=ref,
                prompt_stage=prompt_stage,
                requested_model=request_model,
                generation_params=generation_params,
                frozen_prompt=frozen_prompt,
                record_label=record_label,
            )
            route, kind, note = injection_route_for(result)
            result["inject_kind"] = kind
            result["inject_note"] = note
            result["injection_route"] = route
            result["ai_degraded"] = kind == INJECT_NONE
            result["degrade_reason"] = (
                None
                if not result["ai_degraded"]
                else (
                    result.get("not_requested_reason")
                    or (DEGRADE_PROVIDER_ERROR if result.get("provider_error") else DEGRADE_CANDIDATE_REJECTED)
                )
            )
            result["first_end_to_end_ms"] = None  # 同进程首个 GA 结果后回填
            result["first_end_to_end_note"] = (
                "尚未执行该任务的 GA：首次端到端只在首个 GA 结果后按同进程实测记录"
            )
            candidates[binding.task_id] = result
            if experiment_kind in {"realdata_formal", "isolated_pipeline_test"}:
                result["candidate_source_method"] = group_definitions.get(
                    task_defs.GROUP_FIXTURE, {}
                ).get("candidate_source", "model_candidate_initialization")
                _save_candidate_batches(batch_dir, candidates)
        _save_candidate_batches(batch_dir, candidates)

    runs_path = batch_dir / RUNS_NAME
    executed = failed = 0
    attempts = 0
    skipped = 0
    first_e2e_done: set[str] = set()
    existing = latest_by_run(read_records(runs_path))
    had_existing_runs = bool(existing)
    fail_set = set(fail_runs)

    for task_id, group, seed in plan:
        key = runner_module.run_key(task_id, group, seed)
        binding = bindings[task_id]
        group_definition = dict(group_definitions.get(group) or {})
        group_meta = {
            "arm_id": group_definition.get("arm_id") or ("A" if group == task_defs.GROUP_RANDOM else "B"),
            "group_label": group_labels[group],
            "candidate_source": group_definition.get(
                "candidate_source",
                "none" if group == task_defs.GROUP_RANDOM else "manual_fixture",
            ),
        }
        current = existing.get(key)
        if resuming and should_skip(current):
            skipped += 1
            continue
        if limit is not None and attempts >= limit:
            break
        attempts += 1
        attempt_no = int(current.get("attempt", 0)) + 1 if current else 1
        append_record(
            runs_path,
            {
                "kind": KIND_START,
                "record_schema": RECORD_SCHEMA,
                "label": record_label,
                "batch_id": batch_id,
                "run_key": key,
                "task_id": task_id,
                "stratum": binding.stratum,
                "group": group,
                **group_meta,
                "seed": int(seed),
                "attempt": attempt_no,
            },
        )
        if interrupt_after is not None and attempts > interrupt_after:
            break
        if key in fail_set:
            failed += 1
            append_record(
                runs_path,
                {
                    "kind": KIND_FAILED,
                    "record_schema": RECORD_SCHEMA,
                    "label": record_label,
                    "batch_id": batch_id,
                    "run_key": key,
                    "task_id": task_id,
                    "stratum": binding.stratum,
                    "group": group,
                    **group_meta,
                    "seed": int(seed),
                    "attempt": attempt_no,
                    "error": "自检模拟异常",
                },
            )
            continue
        try:
            record = run_one(
                binding=binding,
                group=group,
                seed=seed,
                candidates=candidates[task_id],
                batch_id=batch_id,
                attempt=attempt_no,
                search=search,
                params=params,
                record_label=record_label,
                group_labels=group_labels,
                group_definitions=group_definitions,
            )
        except Exception as exc:  # noqa: BLE001 - 异常也留痕，不覆盖旧记录
            failed += 1
            append_record(
                runs_path,
                {
                    "kind": KIND_FAILED,
                    "record_schema": RECORD_SCHEMA,
                    "label": record_label,
                    "batch_id": batch_id,
                    "run_key": key,
                    "task_id": task_id,
                    "stratum": binding.stratum,
                    "group": group,
                    **group_meta,
                    "seed": int(seed),
                    "attempt": attempt_no,
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            continue
        # 首次端到端：**只在同一进程内**测（候选请求起点是本进程的 perf_counter）
        batch = candidates[task_id]
        same_process = batch.get("request_started_process") == os.getpid()
        if task_id not in first_e2e_done and same_process and batch.get("first_end_to_end_ms") is None:
            batch["first_end_to_end_ms"] = round(
                (time.perf_counter() - batch["request_started_at"]) * 1000, 3
            )
            batch["first_end_to_end_note"] = (
                "按任务：从该任务候选请求开始，到首个 GA 结果结束（同一进程内实测）；"
                "复用种子的运行不算首次端到端"
            )
            batch["first_end_to_end_run"] = key
            first_e2e_done.add(task_id)
        elif batch.get("first_end_to_end_ms") is None and not same_process:
            batch["first_end_to_end_note"] = (
                "跨进程未测到：本进程没有该任务候选请求的原始起点，不生成「首次实测」"
                "（不跨进程相减，也不覆盖已有测量）"
            )
        record["ai_degraded"] = bool(batch.get("ai_degraded")) and group == task_defs.GROUP_FIXTURE
        record["ai_degrade_reason"] = batch.get("degrade_reason") if record["ai_degraded"] else None
        append_record(runs_path, record)
        executed += 1

    _save_candidate_batches(batch_dir, candidates)
    records = read_records(runs_path)
    step2 = read_step2(batch_dir)
    summary = summarize(
        records,
        batch_id=batch_id,
        plan=plan,
        strata=strata,
        step2=step2,
        candidate_batches=candidates,
        label=record_label,
        experiment_kind=experiment_kind,
        group_labels=group_labels,
    )
    summary["report_title"] = (
        "真实资料正式实验运行报告"
        if experiment_kind == "realdata_formal"
        else "隔离正式入口链路测试报告"
        if experiment_kind == "isolated_pipeline_test"
        else "正式实验流程自检报告"
    )
    report_name = (
        FORMAL_REPORT_NAME
        if experiment_kind == "realdata_formal"
        else PIPELINE_TEST_REPORT_NAME
        if experiment_kind == "isolated_pipeline_test"
        else REPORT_NAME
    )
    summary["this_run"] = {
        "attempts": attempts,
        "executed": executed,
        "failed": failed,
        "skipped": skipped,
        "resumed": resuming and had_existing_runs,
        "interrupted": interrupt_after is not None,
    }
    (batch_dir / SUMMARY_NAME).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8"
    )
    write_csv(records, batch_dir / CSV_NAME)
    (batch_dir / report_name).write_text(render_report(summary), encoding="utf8")
    return {"batch_id": batch_id, "batch_dir": str(batch_dir), "summary": summary}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _algorithm_version() -> str:
    from routesearch import ALGORITHM_VERSION

    return ALGORITHM_VERSION


__all__ = [
    "CANDIDATE_STAGE",
    "CATEGORY_LABELS",
    "CSV_COLUMNS",
    "DEGRADE_BUDGET",
    "DEGRADE_CANDIDATE_REJECTED",
    "DEGRADE_CONFIG_BLOCKED",
    "DEGRADE_NO_PROVIDER",
    "DEGRADE_PROVIDER_ERROR",
    "DEGRADE_SCRIPT_EXHAUSTED",
    "FAULT_DECLARATIONS",
    "FORMAL_DEPENDENCIES",
    "FORMAL_LABEL",
    "FORMAL_REAL_LABEL",
    "FORMAL_TEST_LABEL",
    "FREEZE_STEP1_NAME",
    "FREEZE_STEP2_NAME",
    "FORMAL_REPORT_NAME",
    "PIPELINE_TEST_REPORT_NAME",
    "CANDIDATE_BATCH_NAME",
    "FormalDependencyError",
    "INJECT_DERIVED",
    "INJECT_EMPTY_LEGAL",
    "INJECT_LEGAL_UNPASSED",
    "INJECT_NONE",
    "INJECT_PASSED",
    "InputBinding",
    "KIND_COMPLETE",
    "KIND_FAILED",
    "KIND_START",
    "KINDS",
    "MAX_FEEDBACK_ROUNDS",
    "ModelResponse",
    "ModelResponseProvider",
    "NOT_EXECUTED",
    "PAIRING_BOTH",
    "PAIRING_BOTH_FAILED",
    "PAIRING_ONE",
    "PAIRING_PENDING",
    "RECORD_SCHEMA",
    "REPLAY_NOT_MEASURED",
    "RealAdapterProvider",
    "SELF_CHECK_LABEL",
    "SELF_CHECK_ROOT",
    "STATUS_FAILED",
    "STATUS_NO_FEASIBLE",
    "STATUS_SUCCEEDED",
    "ScriptedProvider",
    "TaskBinding",
    "append_after_call",
    "append_record",
    "binding_by_id",
    "bindings_from_freeze",
    "blockers",
    "categorize",
    "compare_step1",
    "create_freeze",
    "default_scripts",
    "dependency_rows",
    "evaluate_candidates",
    "formal_entry",
    "inspect_formal_batch",
    "injection_route_for",
    "is_final_failure",
    "is_retryable",
    "latest_by_run",
    "new_batch_id",
    "plan_runs",
    "plan_runs_from_step1",
    "params_from_step1",
    "ProviderBlocked",
    "read_records",
    "read_step1",
    "read_step2",
    "register_real_batch",
    "render_report",
    "run_registered_batch",
    "run_one",
    "self_check",
    "should_skip",
    "stratum_map_from_step1",
    "stratum_of",
    "task_spec_from_payload",
    "summarize",
    "synthetic_binding",
    "task_bindings",
    "verify_formal_snapshot",
    "write_csv",
]
