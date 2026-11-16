"""T6 准备阶段：**离线合成演练**实验模块（不是正式论文实证）。

边界（与任务文件一致，代码里也强制）：

- 只用合成数据（`data/synthetic/SYN-DS-T0-v1.json`）与人工候选夹具；
- 只复用现有 `routesearch`（ga-1.1.0）与 `tripcalc` 统一核算，**不复制算法、不调参、不改生产代码**；
- **不访问数据库**（不读写主库、不建临时库）、**不访问网络**、不调用真实模型或地图；
- 演练结果一律标注「合成演练，非正式论文实证」；
- 正式模式未就绪：`experiments.formal.formal_entry()` 明确拒绝，不允许靠改标签把演练变正式。

用法（项目根目录）：

    python -m experiments freeze      # 生成/校验冻结清单
    python -m experiments run         # 跑 200 次演练（幂等续跑）
    python -m experiments verify      # 校验冻结清单未漂移
    python -m experiments index       # 生成证据索引
    python -m experiments formal      # 正式模式入口（明确拒绝）
    python -m experiments all         # 冻结 + 演练 + 索引
"""

from __future__ import annotations

REHEARSAL_LABEL = "合成演练，非正式论文实证"
FORMAL_MODE_READY = False


class RehearsalBoundaryError(RuntimeError):
    """越过离线演练边界（正式模式未就绪、冻结漂移、越权模式等）。"""


__all__ = ["REHEARSAL_LABEL", "FORMAL_MODE_READY", "RehearsalBoundaryError"]
