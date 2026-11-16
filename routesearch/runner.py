"""搜索运行的外层封装：参数范围、本机耗时测量与结果整理。

Django 侧与服务层都用这一层，保证表单、页面与测试走同一套参数校验。
"""

from __future__ import annotations

from dataclasses import dataclass

from .engine import Engine
from .model import SearchInput, SearchOutcome, SearchParams

PARAM_LIMITS = {
    "population": (2, 400),
    "elites": (0, 400),
    "tournament_size": (2, 20),
    "crossover_rate": (0.0, 1.0),
    "mutation_rate": (0.0, 1.0),
    "max_generations": (1, 500),
    "max_submissions": (1, 4000),
    "wall_clock_limit_seconds": (0.5, 600.0),
}


@dataclass(frozen=True)
class RunResult:
    outcome: SearchOutcome
    measurements: dict

    @property
    def succeeded(self) -> bool:
        return self.outcome.succeeded

    def as_dict(self) -> dict:
        payload = self.outcome.as_dict()
        payload["measurements"] = dict(self.measurements)
        return payload


def run_measured_search(
    search_input: SearchInput,
    params: SearchParams | None = None,
    *,
    seed: int = 0,
) -> RunResult:
    """跑一次搜索，并单独记录「实测耗时」与「是否触发墙钟上限」。"""

    engine = Engine(search_input, params, seed=seed)
    outcome = engine.run()
    measurements = {
        "duration_ms": outcome.duration_ms,
        "wall_clock_limit_seconds": engine.params.wall_clock_limit_seconds,
        "wall_clock_triggered": outcome.stop_reason == "wall_clock_exhausted",
        "note": "耗时只用于安全上限，不作为性能承诺。",
    }
    return RunResult(outcome=outcome, measurements=measurements)
