"""遗传算子：锦标赛选择、顺序交叉、交换/反转与可选位变异、修复、精英保留。

选择位按**景点ID绑定**，排列改变不会把选择位错配到另一个景点。
任何算子之后都做一次修复：排列仍是全候选唯一排列、选择位只含已知候选、
必去景点的选择位保持选中。
"""

from __future__ import annotations

import random

from .model import Evaluation, Individual, SearchParams, with_selection


def tournament(
    rng: random.Random,
    population: tuple[Individual, ...],
    evaluations: dict[tuple, Evaluation],
    size: int,
) -> Individual:
    """锦标赛选择：从 size 个随机个体里取排序键最小的一个。"""

    contenders = [population[rng.randrange(len(population))] for _ in range(max(2, size))]
    best = contenders[0]
    best_key = evaluations[best.gene_key].sort_key
    for candidate in contenders[1:]:
        key = evaluations[candidate.gene_key].sort_key
        if key < best_key:
            best, best_key = candidate, key
    return best


def order_crossover(rng: random.Random, first: Individual, second: Individual) -> tuple[str, ...]:
    """顺序交叉（OX）：保留一段连续片段，其余按另一父代的相对顺序补齐。"""

    size = len(first.permutation)
    if size < 2:
        return tuple(first.permutation)
    left, right = sorted(rng.sample(range(size), 2))
    child: list[str | None] = [None] * size
    child[left : right + 1] = first.permutation[left : right + 1]
    taken = {code for code in child if code is not None}
    filler = [code for code in second.permutation if code not in taken]
    cursor = 0
    for position in range(size):
        if child[position] is None:
            child[position] = filler[cursor]
            cursor += 1
    return tuple(code for code in child if code is not None)


def blend_selection(rng: random.Random, first: Individual, second: Individual) -> frozenset[str]:
    """选择位按景点ID逐位继承：每个候选随机取自一个父代。

    **随机协议（跨进程可复现的前提）**：遍历顺序必须是候选ID的**稳定顺序**
    —— 这里按字典序排序，于是第 k 次 `rng.random()` 永远绑定到排序后第 k 个景点。

    历史缺陷（`ga-1.0.0`）：这里原来遍历 `set(first.permutation) | set(second.permutation)`，
    字符串集合的迭代顺序受 Python hash 随机化（`PYTHONHASHSEED`）影响，
    同一个 `Random(seed)` 会把随机数分配给**不同景点**，跨进程结果不可复现。
    """

    selected = set()
    for code in sorted(set(first.permutation) | set(second.permutation)):
        source = first if rng.random() < 0.5 else second
        if code in source.selected:
            selected.add(code)
    return frozenset(selected)


def mutate(
    rng: random.Random,
    individual: Individual,
    params: SearchParams,
    *,
    mutate_order: bool = True,
    mutate_selection: bool = True,
) -> Individual:
    """交换、反转与可选位变异。"""

    permutation = list(individual.permutation)
    size = len(permutation)
    if mutate_order and size >= 2:
        if rng.random() < params.mutation_rate:
            first, second = rng.sample(range(size), 2)
            permutation[first], permutation[second] = permutation[second], permutation[first]
        if rng.random() < params.mutation_rate:
            left, right = sorted(rng.sample(range(size), 2))
            permutation[left : right + 1] = list(reversed(permutation[left : right + 1]))

    selected = set(individual.selected)
    if mutate_selection and permutation:
        if rng.random() < params.mutation_rate:
            code = permutation[rng.randrange(size)]
            if code in selected:
                selected.discard(code)
            else:
                selected.add(code)

    return with_selection(Individual(permutation=tuple(permutation), selected=frozenset(selected)), selected)


def repair(individual: Individual, searchable_ids: tuple[str, ...], must_visit_ids: tuple[str, ...]) -> Individual:
    """修复：唯一全排列 + 选择位合法 + 必去选择位保持。"""

    allowed = set(searchable_ids)
    seen: list[str] = []
    for code in individual.permutation:
        if code in allowed and code not in seen:
            seen.append(code)
    for code in searchable_ids:
        if code not in seen:
            seen.append(code)
    selected = {code for code in individual.selected if code in allowed}
    selected.update(code for code in must_visit_ids if code in allowed)
    return Individual(permutation=tuple(seen), selected=frozenset(selected))


def make_random_individual(
    rng: random.Random,
    searchable_ids: tuple[str, ...],
    must_visit_ids: tuple[str, ...],
    *,
    selection_probability: float = 0.6,
) -> Individual:
    """随机个体：随机排列 + 逐景点随机的选择位（必去强制选中）。"""

    permutation = list(searchable_ids)
    rng.shuffle(permutation)
    selected = {
        code for code in searchable_ids if code in set(must_visit_ids) or rng.random() < selection_probability
    }
    return Individual(permutation=tuple(permutation), selected=frozenset(selected))


def make_baseline_individual(searchable_ids: tuple[str, ...]) -> Individual:
    """确定性基线个体：全选且按给定顺序排列，保证初始种群至少有一个可解释的起点。"""

    return Individual(permutation=tuple(searchable_ids), selected=frozenset(searchable_ids))


def make_must_visit_individual(
    searchable_ids: tuple[str, ...], must_visit_ids: tuple[str, ...]
) -> Individual:
    """只含必去景点的确定性个体，保证必去组合至少被评价一次。"""

    must = tuple(code for code in searchable_ids if code in set(must_visit_ids))
    return Individual(permutation=tuple(searchable_ids), selected=frozenset(must))


def derive_from_seed_route(
    route: tuple[str, ...], searchable_ids: tuple[str, ...], must_visit_ids: tuple[str, ...]
) -> tuple[Individual, list[str]]:
    """把一条外部候选路线转成合法个体，返回 (派生个体, 被补上的必去景点)。

    补全规则：缺的必去景点按可搜索顺序**插在候选路线之前**，候选自身的相对顺序保持不变；
    其余未被选中的候选排在后面。补全后的派生个体与原候选区分。
    """

    allowed = set(searchable_ids)
    ordered = [code for code in route if code in allowed]
    chosen = set(ordered)
    must = set(must_visit_ids)
    added = [code for code in searchable_ids if code in must and code not in chosen]
    rest = [code for code in searchable_ids if code not in chosen and code not in set(added)]
    individual = Individual(
        permutation=tuple(added) + tuple(ordered) + tuple(rest),
        selected=frozenset(chosen) | frozenset(added),
    )
    return individual, added


__all__ = [
    "blend_selection",
    "derive_from_seed_route",
    "make_baseline_individual",
    "make_must_visit_individual",
    "make_random_individual",
    "mutate",
    "order_crossover",
    "repair",
    "tournament",
]
