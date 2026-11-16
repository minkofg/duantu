"""人工候选夹具（fixture/manual）。

来源声明：这些路线由**人工手写**，用于「固定位置候选替换」实验组，
**不是模型生成**、也不冒充真实 AI 候选；每条都带 `fixture/manual:<batch>` 来源标记。

每个任务至多 3 条候选，同一批供 10 个种子复用。
其中刻意包含**非法候选**（未知编码、重复编码）与**缺必去候选**，
用于验证引擎的拒绝/补全诊断路径（不为了好看而只放合法候选）。
"""

from __future__ import annotations

FIXTURE_BATCH = "fixture/manual:batch-1"


def source_label(index: int) -> str:
    return f"{FIXTURE_BATCH}#{index + 1}"


#: 任务 → 人工候选路线（≤3 条）
FIXTURE_ROUTES: dict[str, tuple[tuple[str, ...], ...]] = {
    "T01-initial-baseline": (
        ("SYN-A", "SYN-B", "SYN-C"),
        ("SYN-B", "SYN-C", "SYN-E"),
        ("SYN-A", "SYN-D", "SYN-E"),
    ),
    "T02-initial-must-visit-c": (
        ("SYN-A", "SYN-C"),
        ("SYN-A", "SYN-B"),  # 缺必去丙 → 应被补全并标记为派生个体
    ),
    "T03-initial-tight-budget": (
        ("SYN-A",),
        ("SYN-A", "SYN-C"),  # 门票 75 元 > 预算 60 元 → 预算失败
    ),
    "T04-initial-tight-time": (
        ("SYN-B",),
        ("SYN-A",),
        ("SYN-A", "SYN-B"),
    ),
    "T05-initial-rest-noon": (
        ("SYN-A", "SYN-B"),
        ("SYN-B", "SYN-C"),
        ("SYN-A", "SYN-C"),
    ),
    "T06-initial-reservation": (
        ("SYN-C", "SYN-D"),
        ("SYN-D",),
        ("SYN-C",),
    ),
    "T07-remaining-normal": (
        ("SYN-A", "SYN-B"),
        ("SYN-D", "SYN-E"),
        ("SYN-B", "SYN-A"),
    ),
    "T08-remaining-return-only": (),  # 无可变候选，仅返程
    "T09-initial-missing-transport": (
        ("SYN-A",),  # 固定前缀是丙，所以这条等价于 丙→甲，必然需要被移除的路段
        ("SYN-A", "SYN-C"),  # 含不可搜索的固定前缀节点 → 应被拒绝并留痕
    ),
    "T10-initial-unknown-price": (
        ("SYN-D", "SYN-E"),
        ("SYN-E", "SYN-D"),
        ("SYN-D",),  # 缺必去戊 → 应被补全并标记为派生个体
    ),
}

#: 任务 → 刻意注入的非法候选（未知编码 / 重复编码），用于诊断留痕验证
ILLEGAL_CANDIDATES: dict[str, tuple[tuple[str, ...], ...]] = {
    "T02-initial-must-visit-c": (("SYN-Z",),),
    "T03-initial-tight-budget": (("SYN-A", "SYN-A"),),
}

def routes_for(task_id: str) -> tuple[tuple[str, ...], ...]:
    """该任务使用的全部候选（合法 + 刻意非法），总数仍不超过 3 条。"""

    legal = FIXTURE_ROUTES.get(task_id, ())
    illegal = ILLEGAL_CANDIDATES.get(task_id, ())
    return tuple(legal) + tuple(illegal)


def sources_for(task_id: str) -> tuple[str, ...]:
    return tuple(source_label(index) for index in range(len(routes_for(task_id))))


def fixture_payload() -> dict[str, dict]:
    """冻结清单用的夹具定义（含来源标记与非法候选说明）。"""

    return {
        task_id: {
            "source": FIXTURE_BATCH,
            "note": "人工手写候选；非模型生成、非真实 AI",
            "routes": [list(route) for route in routes_for(task_id)],
            "sources": list(sources_for(task_id)),
            "illegal_routes": [list(route) for route in ILLEGAL_CANDIDATES.get(task_id, ())],
            "max_routes": 3,
        }
        for task_id in sorted(set(FIXTURE_ROUTES) | set(ILLEGAL_CANDIDATES))
    }


__all__ = [
    "FIXTURE_BATCH",
    "FIXTURE_ROUTES",
    "ILLEGAL_CANDIDATES",
    "fixture_payload",
    "routes_for",
    "source_label",
    "sources_for",
]
