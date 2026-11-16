"""局部随机源。

初始化与演化各自持有独立的 `random.Random`，互不干扰，也不读写全局随机状态。
另外保留「派生种子」接缝：将来把固定位置替换成外部候选（T4 的 AI 种子）时使用，
本阶段只提供确定性的种子派生与来源标记，不接入任何模型。
"""

from __future__ import annotations

import random

DERIVED_SEED_SLOTS = 3
_GOLDEN = 0x9E3779B9


def init_rng(seed: int) -> random.Random:
    """初始化专用随机源。"""

    return random.Random(int(seed))


def evolve_rng(seed: int) -> random.Random:
    """演化专用随机源：与初始化分离，保证两条流互不干扰。"""

    return random.Random(int(seed) ^ _GOLDEN)


def derived_seeds(seed: int, slots: int = DERIVED_SEED_SLOTS) -> tuple[int, ...]:
    """最多 3 个确定性派生种子，保留给「固定位置替换」的后续接缝。"""

    slots = max(0, min(int(slots), DERIVED_SEED_SLOTS))
    base = random.Random(int(seed) ^ 0x5BF03635)
    return tuple(base.randrange(1, 2**31 - 1) for _ in range(slots))


def seed_source_label(slots: int = DERIVED_SEED_SLOTS) -> str:
    """来源标记：本阶段的派生种子是本地人工种子，不是模型响应。"""

    return f"local-derived-seed:{max(0, min(int(slots), DERIVED_SEED_SLOTS))}"
