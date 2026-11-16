"""四个不超过 6 景点的小案例：独立枚举 + 手算规则，与遗传算法结果对照。

独立性说明：
- 本工具**直接读取 T0 样例 JSON**，不使用 `tripcalc` 的数据适配器；
- 时间轴、开放窗口、固定休息、预算与兴趣分按**独立实现的手算规则**计算，
  不复用生产核算器的代码，也不把它的输出当作唯一正确答案；
- 另用统一核算 `tripcalc.calculate` 交叉核对同一路线的结论，两者不一致时如实记录。

用法：
    .venv\\Scripts\\python.exe tools\\check_search_cases.py
"""

from __future__ import annotations

import itertools
import json
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from routesearch import MODE_INITIAL, MODE_REMAINING, SearchInput, SearchParams, build_request, run_measured_search  # noqa: E402
from tripcalc import calculate  # noqa: E402

SAMPLE = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"
ORIGIN = "SYN-O0"
DEV_SEED = 20261025


# --------------------------------------------------------------------------- #
# 独立输入读取（不经过 tripcalc 适配器）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RawNode:
    node_id: str
    name: str
    kind: str
    enabled: bool
    tags: tuple[str, ...]
    ticket_cents: int | None
    visit_seconds: int | None
    window: tuple[int, int] | None
    requires_reservation: bool
    rest_allowed: bool


def load_raw(path: Path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    nodes: dict[str, RawNode] = {}
    for item in raw["nodes"]:
        window = None
        if item.get("open_window_status") == "known" and isinstance(item.get("open_window"), dict):
            window = (int(item["open_window"]["open_start_sod"]), int(item["open_window"]["open_end_sod"]))
        nodes[str(item["node_id"])] = RawNode(
            node_id=str(item["node_id"]),
            name=str(item["name"]),
            kind=str(item["kind"]),
            enabled=bool(item.get("enabled", True)),
            tags=tuple(str(tag) for tag in item.get("tags", ())),
            ticket_cents=item.get("ticket_price_cents"),
            visit_seconds=item.get("visit_duration_seconds"),
            window=window,
            requires_reservation=bool(item.get("requires_reservation", False)),
            rest_allowed=bool(item.get("rest_allowed", False)),
        )
    legs = {
        (str(item["from_node_id"]), str(item["to_node_id"])): int(item["duration_seconds"])
        for item in raw["transport"]
    }
    return nodes, legs


# --------------------------------------------------------------------------- #
# 独立手算规则
# --------------------------------------------------------------------------- #


def hand_evaluate(
    route: tuple[str, ...],
    *,
    nodes: dict[str, RawNode],
    legs: dict[tuple[str, str], int],
    depart: int,
    deadline: int,
    budget: int,
    tags: tuple[str, ...],
    rests: tuple[tuple[int, int], ...],
    must_visit: tuple[str, ...],
    start_node: str = ORIGIN,
    start_sod: int | None = None,
    finished: tuple[str, ...] = (),
    reservations: tuple[str, ...] = (),
) -> dict:
    """独立实现的时间轴与费用手算规则。

    规则（与业务规格一致，但代码完全独立）：
    - 起点出发，按顺序逐个景点，最后返回起点；
    - 到得早于开放窗口则等待；游览必须整段落在窗口内；
    - 固定休息不得与驾车或游览重叠，只能放在起点或允许休息的景点；
      单段休息在全部可放位置里取**最早结束**的可行时间轴（P02）；
    - 游览结束不晚于返程截止；
    - 门票按标准票价累加，不超过预算；
    - 兴趣分为所选景点与兴趣标签交集数量之和。
    """

    reasons: list[str] = []
    for code in route:
        node = nodes.get(code)
        if node is None:
            return {"feasible": False, "reasons": [f"缺少资料：{code}"]}
        if not node.enabled:
            reasons.append(f"{code} 已停用")
        if node.ticket_cents is None or node.visit_seconds is None:
            reasons.append(f"{code} 资料缺失")
    missing_must = [code for code in must_visit if code not in route and code not in finished]
    if missing_must:
        reasons.append("必去未满足：" + "、".join(missing_must))

    reserved_missing = [code for code in route if nodes[code].requires_reservation and code not in reservations]
    if reserved_missing:
        reasons.append("未确认预约：" + "、".join(reserved_missing))

    interest = sum(len(set(nodes[code].tags) & set(tags)) for code in route)
    ticket = sum(int(nodes[code].ticket_cents or 0) for code in route)

    def run_timeline(insert_at: int | None) -> tuple[int, int] | None:
        """把单段固定休息插在指定的停顿点，返回 (结束时刻, 交通秒)；不可行返回 None。

        停顿点：0 = 起点出发前；2i+1 = 到达第 i 个景点后、游览前；2i+2 = 游览结束后；
        最后一个 = 返回起点后。全部停顿点里取最早结束的可行时间轴。
        """

        now = depart if start_sod is None else start_sod
        current = start_node
        drive = 0
        pause = 0
        rest_used = False

        def place_rest(at_node: str) -> bool:
            nonlocal now, rest_used
            if insert_at is None or insert_at != pause:
                return True
            if rest_used:
                return True
            if not (at_node == ORIGIN or nodes[at_node].rest_allowed):
                return False
            start, end = rests[0]
            if now > end:
                return False
            now = max(now, start) + (end - start)
            rest_used = True
            return True

        if not place_rest(current):
            return None
        pause += 1
        for code in route:
            seconds = legs.get((current, code))
            if seconds is None:
                return None
            drive += seconds
            now += seconds
            current = code
            if not place_rest(current):
                return None
            pause += 1
            node = nodes[code]
            if node.window is not None:
                now = max(now, node.window[0])
            now += int(node.visit_seconds or 0)
            if node.window is not None and now > node.window[1]:
                return None
            if not place_rest(current):
                return None
            pause += 1
        seconds = legs.get((current, ORIGIN))
        if seconds is None:
            return None
        drive += seconds
        now += seconds
        current = ORIGIN
        if not place_rest(current):
            return None
        if rests and not rest_used:
            return None
        return now, drive

    pause_points = 2 * len(route) + 2
    gaps = list(range(pause_points)) if rests else [None]
    candidates = []
    for gap in gaps:
        outcome = run_timeline(gap)
        if outcome is not None:
            candidates.append(outcome)
    if not candidates:
        reasons.append("时间轴不可行")
        return {
            "feasible": False,
            "reasons": reasons,
            "interest": interest,
            "count": len(route),
            "ticket": ticket,
        }
    finish, drive = min(candidates)
    if finish > deadline:
        reasons.append(f"超过返程截止 {finish - deadline} 秒")
    if ticket > budget:
        reasons.append(f"超过预算 {ticket - budget} 分")
    return {
        "feasible": not reasons,
        "reasons": reasons,
        "finish": finish,
        "drive": drive,
        "interest": interest,
        "count": len(route),
        "ticket": ticket,
    }


def enumerate_best(candidates: tuple[str, ...], **kwargs) -> tuple[tuple[str, ...], dict]:
    """枚举全部子集与排列，返回参考最优路线与结论。"""

    best_route: tuple[str, ...] = ()
    best: dict = {"feasible": False, "reasons": ["未枚举到可行方案"]}
    best_key = None
    for size in range(len(candidates) + 1):
        for subset in itertools.combinations(candidates, size):
            for route in itertools.permutations(subset):
                outcome = hand_evaluate(route, **kwargs)
                if not outcome["feasible"]:
                    continue
                key = (-outcome["interest"], -outcome["count"], outcome["drive"])
                if best_key is None or key < best_key:
                    best_key, best_route, best = key, route, outcome
    return best_route, best


# --------------------------------------------------------------------------- #
# 统一核算交叉核对
# --------------------------------------------------------------------------- #


def cross_check(search_input: SearchInput, route: tuple[str, ...]) -> dict:
    """用统一核算交叉核对同一路线；不作为独立参考的替代。"""

    result = calculate(build_request(search_input, route))
    return {
        "formally_passed": bool(result.formally_passed),
        "interest_score": result.interest_score,
        "planned_count": len(result.planned_node_ids),
        "drive_seconds": result.total_drive_seconds,
        "finish_sod": result.finish_sod,
        "conflicts": [item.code for item in result.conflicts],
    }


def run_ga(search_input: SearchInput, *, seed: int, params: SearchParams) -> dict:
    outcome = run_measured_search(search_input, params, seed=seed).outcome
    return {
        "status": outcome.status,
        "stop_reason": outcome.stop_reason,
        "counts": dict(outcome.counts),
        "best_order": list(outcome.best.route) if outcome.best is not None else [],
        "final": None if outcome.final_verification is None else outcome.final_verification.summary(),
        "duration_ms": outcome.duration_ms,
    }


def main() -> int:
    nodes, legs = load_raw(SAMPLE)
    attractions = tuple(code for code in sorted(nodes) if nodes[code].kind == "attraction")
    params = SearchParams(population=40, max_generations=40, max_submissions=2000)
    failures: list[str] = []

    def make_input(*, mode, searchable, must_visit, depart, deadline, budget, rests, tags, execution=None,
                   finished=(), reservations=()) -> SearchInput:
        from tripcalc import Duration, Interval, LegSnapshot, Money, NodeSnapshot, ValueStatus

        def status(value):
            return ValueStatus(value) if value in {"known", "unknown", "not_applicable"} else ValueStatus.UNKNOWN

        node_snapshots = tuple(
            NodeSnapshot(
                node_id=item.node_id,
                name=item.name,
                kind=item.kind,
                enabled=item.enabled,
                tags=item.tags,
                ticket=Money(status(_ticket_status(item)), item.ticket_cents),
                visit_duration=Duration(status(_duration_status(item)), item.visit_seconds),
                open_windows=() if item.window is None else (Interval(item.window[0], item.window[1]),),
                open_windows_status=ValueStatus.KNOWN if item.window else ValueStatus.NOT_APPLICABLE,
                requires_reservation=item.requires_reservation,
                rest_allowed=item.rest_allowed,
            )
            for item in nodes.values()
        )
        leg_snapshots = tuple(LegSnapshot(a, b, seconds) for (a, b), seconds in legs.items())
        return SearchInput(
            mode=mode,
            date="2026-10-24",
            origin_id=ORIGIN,
            depart_sod=depart,
            deadline_sod=deadline,
            budget_cents=budget,
            interest_tags=tags,
            reservation_ids=reservations,
            rest_intervals=tuple(Interval(a, b, "固定休息") for a, b in rests),
            nodes=node_snapshots,
            legs=leg_snapshots,
            searchable_ids=tuple(searchable),
            must_visit_ids=tuple(must_visit),
            execution=execution,
            dataset_note="SYN-DS-T0/1.0.0",
            request_id="case",
        )

    # ---- 案例 1：初始选点与排序 ----
    case1 = make_input(
        mode=MODE_INITIAL,
        searchable=attractions,
        must_visit=(),
        depart=35100,
        deadline=64800,
        budget=5000,
        rests=(),
        tags=("历史", "自然"),
    )
    reference_route, reference = enumerate_best(
        attractions,
        nodes=nodes,
        legs=legs,
        depart=35100,
        deadline=64800,
        budget=5000,
        tags=("历史", "自然"),
        rests=(),
        must_visit=(),
    )
    ga1 = run_ga(case1, seed=DEV_SEED, params=params)
    check1 = cross_check(case1, reference_route)
    ok1 = ga1["status"] == "succeeded" and ga1["final"] is not None and (
        (-ga1["final"]["interest_score"], -ga1["final"]["planned_count"], ga1["final"]["drive_seconds"])
        <= (-reference.get("interest", 0), -reference.get("count", 0), reference.get("drive", 10**9))
    )
    print("案例1 初始选点与排序")
    print("  枚举范围：%d 个景点的全部子集与排列（%d 条路线）" % (len(attractions), sum(
        len(list(itertools.permutations(s))) for size in range(len(attractions) + 1)
        for s in itertools.combinations(attractions, size))))
    print("  独立手算参考：%s 兴趣=%s 景点=%s 交通=%s 结束=%s" % (
        ",".join(reference_route), reference.get("interest"), reference.get("count"), reference.get("drive"), reference.get("finish")))
    print("  统一核算交叉核对：%s" % json.dumps(check1, ensure_ascii=False))
    print("  GA 实际：%s" % json.dumps(ga1, ensure_ascii=False))
    print("  结论：%s" % ("命中参考目标" if ok1 else "未命中参考目标（如实记录）"))
    if not ok1:
        failures.append("案例1 未命中参考目标")

    # ---- 案例 2：时间窗与固定休息 ----
    case2 = make_input(
        mode=MODE_INITIAL,
        searchable=attractions,
        must_visit=("SYN-A",),
        depart=35100,
        deadline=61200,
        budget=6000,
        rests=((43200, 46800),),
        tags=("历史", "自然"),
    )
    ref2_route, ref2 = enumerate_best(
        attractions,
        nodes=nodes,
        legs=legs,
        depart=35100,
        deadline=61200,
        budget=6000,
        tags=("历史", "自然"),
        rests=((43200, 46800),),
        must_visit=("SYN-A",),
    )
    ga2 = run_ga(case2, seed=DEV_SEED, params=params)
    check2 = cross_check(case2, ref2_route)
    ok2 = ga2["status"] == "succeeded" and ga2["final"] is not None and (
        (-ga2["final"]["interest_score"], -ga2["final"]["planned_count"], ga2["final"]["drive_seconds"])
        <= (-ref2.get("interest", 0), -ref2.get("count", 0), ref2.get("drive", 10**9))
    )
    print("案例2 时间窗与固定休息")
    print("  独立手算参考：%s 兴趣=%s 景点=%s 交通=%s 结束=%s" % (
        ",".join(ref2_route), ref2.get("interest"), ref2.get("count"), ref2.get("drive"), ref2.get("finish")))
    print("  统一核算交叉核对：%s" % json.dumps(check2, ensure_ascii=False))
    print("  GA 实际：%s" % json.dumps(ga2, ensure_ascii=False))
    print("  结论：%s" % ("命中参考目标" if ok2 else "未命中参考目标（如实记录）"))
    if not ok2:
        failures.append("案例2 未命中参考目标")

    # ---- 案例 3：剩余事实与当前活动 ----
    from tripcalc import CurrentActivity, ExecutionSnapshot, Interval, Money, Payment, VisitRecord, ValueStatus

    execution = ExecutionSnapshot(
        current_sod=46800,  # 13:00
        current_location_id="SYN-A",
        visits=(
            # B 已完成（09:45 出发、11:35 离开）；A 是仍在游览的当前活动
            VisitRecord(node_id="SYN-B", arrive_sod=36300, visit_start_sod=36300, leave_sod=41700, result="completed"),
            VisitRecord(node_id="SYN-A", arrive_sod=43200, visit_start_sod=43200),
        ),
        payments=(Payment("SYN-B", Money.known(0)),),
        current_activity=CurrentActivity(node_id="SYN-A", visit_start_sod=43200, estimated_leave_sod=50400),
    )
    remaining_candidates = ("SYN-C", "SYN-D", "SYN-E")
    case3 = make_input(
        mode=MODE_REMAINING,
        searchable=remaining_candidates,
        must_visit=("SYN-D",),
        depart=0,
        deadline=68400,
        budget=8000,
        rests=(),
        tags=("自然", "艺术"),
        execution=execution,
        finished=("SYN-B",),
        reservations=("SYN-D",),
    )
    ref3_route, ref3 = enumerate_best(
        remaining_candidates,
        nodes=nodes,
        legs=legs,
        depart=50400,
        deadline=68400,
        budget=8000,
        tags=("自然", "艺术"),
        rests=(),
        must_visit=("SYN-D",),
        start_node="SYN-A",
        start_sod=50400,
        finished=("SYN-B",),
        reservations=("SYN-D",),
    )
    ga3 = run_ga(case3, seed=DEV_SEED, params=params)
    check3 = cross_check(case3, ref3_route)
    ok3 = ga3["status"] == "succeeded" and ga3["final"] is not None and (
        (-ga3["final"]["interest_score"], -ga3["final"]["planned_count"], ga3["final"]["drive_seconds"])
        <= (-ref3.get("interest", 0), -ref3.get("count", 0), ref3.get("drive", 10**9))
    )
    print("案例3 剩余事实与当前活动")
    print("  独立手算参考：%s 兴趣=%s 景点=%s 交通=%s 结束=%s" % (
        ",".join(ref3_route), ref3.get("interest"), ref3.get("count"), ref3.get("drive"), ref3.get("finish")))
    print("  统一核算交叉核对：%s" % json.dumps(check3, ensure_ascii=False))
    print("  GA 实际：%s" % json.dumps(ga3, ensure_ascii=False))
    print("  结论：%s" % ("命中参考目标" if ok3 else "未命中参考目标（如实记录）"))
    if not ok3:
        failures.append("案例3 未命中参考目标")

    # ---- 案例 4：不可行与仅返程边界 ----
    case4 = make_input(
        mode=MODE_INITIAL,
        searchable=attractions,
        must_visit=(),
        depart=35100,
        deadline=37800,  # 10:30 截止：任何景点都来不及
        budget=100,
        rests=(),
        tags=("历史",),
    )
    ref4_route, ref4 = enumerate_best(
        attractions,
        nodes=nodes,
        legs=legs,
        depart=35100,
        deadline=37800,
        budget=100,
        tags=("历史",),
        rests=(),
        must_visit=(),
    )
    ga4 = run_ga(case4, seed=DEV_SEED, params=params)
    print("案例4 不可行与仅返程边界")
    print("  独立手算参考：%s（枚举结果：%s）" % (",".join(ref4_route) or "无可行", ref4.get("reasons")))
    print("  GA 实际：%s" % json.dumps(ga4, ensure_ascii=False))
    ok4a = ga4["status"] == "no_feasible" and ga4["best_order"] == [] and not ref4_route
    print("  结论：%s" % ("一致：预算内未发现可行方案，且未伪造通过" if ok4a else "与独立枚举不一致（如实记录）"))
    if not ok4a:
        failures.append("案例4 不可行边界不一致")

    # 仅返程：全部景点已完成、没有当前活动
    execution5 = ExecutionSnapshot(
        current_sod=57600,
        current_location_id="SYN-E",
        visits=tuple(
            VisitRecord(node_id=code, arrive_sod=36000, visit_start_sod=36000, leave_sod=39600, result="completed")
            for code in attractions
        ),
        payments=tuple(Payment(code, Money.known(nodes[code].ticket_cents or 0)) for code in attractions),
    )
    case5 = make_input(
        mode=MODE_REMAINING,
        searchable=(),
        must_visit=(),
        depart=0,
        deadline=64800,
        budget=20000,
        rests=(),
        tags=("历史",),
        execution=execution5,
        finished=attractions,
    )
    ga5 = run_ga(case5, seed=DEV_SEED, params=params)
    ref5_route, ref5 = enumerate_best(
        (),
        nodes=nodes,
        legs=legs,
        depart=57600,
        deadline=64800,
        budget=20000,
        tags=("历史",),
        rests=(),
        must_visit=(),
        start_node="SYN-E",
        start_sod=57600,
        finished=attractions,
    )
    print("  仅返程参考：%s 结束=%s 交通=%s" % (",".join(ref5_route) or "空路线", ref5.get("finish"), ref5.get("drive")))
    print("  仅返程 GA：%s" % json.dumps(ga5, ensure_ascii=False))
    ok5 = ga5["status"] == "succeeded" and ga5["best_order"] == [] and ref5.get("feasible")
    print("  结论：%s" % ("一致：空路线即仅返程，正式通过" if ok5 else "与独立枚举不一致（如实记录）"))
    if not ok5:
        failures.append("案例4 仅返程边界不一致")

    print()
    print("汇总：%d 个案例未命中" % len(failures))
    for item in failures:
        print("  -", item)
    return 1 if failures else 0


def _ticket_status(node: RawNode) -> str:
    return "known" if node.ticket_cents is not None else "not_applicable"


def _duration_status(node: RawNode) -> str:
    return "known" if node.visit_seconds is not None else "not_applicable"


if __name__ == "__main__":
    raise SystemExit(main())
