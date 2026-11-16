"""幂等：易重复写入用请求标识保护。"""

from __future__ import annotations

import hashlib
import json
from typing import Callable

from django.db import IntegrityError, transaction

from .errors import IdempotencyConflict
from .models import IdempotencyRecord


def payload_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_idempotent(
    *,
    owner,
    scope: str,
    key: str,
    payload: dict,
    action: Callable[[object], dict],
    prepare: Callable[[], object] | None = None,
) -> tuple[dict, bool]:
    """执行带幂等保护的写入。

    返回 `(response, replayed)`：
    - 首次执行 → 写入幂等记录并返回 `(结果, False)`。
    - 同 key 同载荷重复 → 直接返回原结果 `(原结果, True)`，**不再重复核算、也不检查 revision**。
    - 同 key 不同载荷 → 抛 `IdempotencyConflict`。
    - 并发插入冲突由唯一约束兜底，回滚本次写入后重读比较，不产生半份结果。

    事务边界：`prepare()` 在**任何事务之外**执行（长一点的核算放这里），
    只有真正的写入才进入 `transaction.atomic()`；调用方不能把核算偷偷放进 action 里
    再声称它是事务外准备。
    """

    digest = payload_hash(payload)
    existing = IdempotencyRecord.objects.filter(owner=owner, scope=scope, key=key).first()
    if existing is not None:
        if existing.payload_hash != digest:
            raise IdempotencyConflict(
                "同一请求标识被用于不同内容，已拒绝。", scope=scope, key=key
            )
        return existing.response_json, True

    prepared = prepare() if prepare is not None else None

    try:
        with transaction.atomic():
            response = action(prepared)
            IdempotencyRecord.objects.create(
                owner=owner,
                scope=scope,
                key=key,
                payload_hash=digest,
                response_json=response,
            )
        return response, False
    except IntegrityError:
        existing = IdempotencyRecord.objects.filter(owner=owner, scope=scope, key=key).first()
        if existing is None:
            raise
        if existing.payload_hash != digest:
            raise IdempotencyConflict(
                "同一请求标识被用于不同内容，已拒绝。", scope=scope, key=key
            ) from None
        return existing.response_json, True
