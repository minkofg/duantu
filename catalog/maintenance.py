"""公共资料变更协议。

目标：**真实变化**才推进一次 `CatalogState.revision`，并且与资料更新落在同一个事务里。

- 有维护上下文时，模型/关系层只记录“发生了变化”，由上下文退出时统一推进一次；
- 没有维护上下文时（脚本、shell、测试直接改 ORM），立即推进一次；
- 无变化的保存、重复导入不会虚增 revision；
- revision 只表示“公共资料被维护过”，**不代表已经核实的真实资料变化**。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager


class MaintenanceState:
    def __init__(self) -> None:
        self.changed = False
        self.reasons: list[str] = []

    def mark(self, reason: str) -> None:
        self.changed = True
        if reason not in self.reasons:
            self.reasons.append(reason)


_state = threading.local()


def current_state() -> MaintenanceState | None:
    return getattr(_state, "value", None)


def note_change(reason: str) -> None:
    """记录一次真实资料变化。"""

    active = current_state()
    if active is not None:
        active.mark(reason)
        return
    from .models import CatalogState

    CatalogState.bump()


@contextmanager
def catalog_maintenance(bump: bool = True):
    """一次维护操作内最多推进一次 revision。

    事务边界要求：调用方必须写成 `with transaction.atomic(), catalog_maintenance():`，
    这样维护上下文先退出（此时仍在事务内），再由事务提交——资料与 revision 同一提交。

    - 块内抛异常时**不推进** revision，也不向上合并变化标记（失败不留痕）；
    - `bump=False` 用于调用方自己决定何时推进（例如后台一次请求分多个阶段），
      此时仍会把变化标记合并到外层上下文。
    """

    outer = current_state()
    inner = MaintenanceState()
    _state.value = inner
    failed = False
    try:
        yield inner
    except BaseException:
        failed = True
        raise
    finally:
        _state.value = outer
        if inner.changed and not failed:
            if bump:
                from .models import CatalogState

                CatalogState.bump()
            if outer is not None:
                outer.changed = True
                for reason in inner.reasons:
                    if reason not in outer.reasons:
                        outer.reasons.append(reason)


def row_differs(instance) -> bool:
    """判断保存是否真的会改动数据库里的行（忽略 auto_now / auto_now_add）。"""

    if instance._state.adding:
        return True
    old = type(instance)._default_manager.filter(pk=instance.pk).values().first()
    if old is None:
        return True
    for field in instance._meta.concrete_fields:
        if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
            continue
        if getattr(instance, field.attname) != old.get(field.attname):
            return True
    return False


def old_row(instance) -> dict | None:
    if instance._state.adding or instance.pk is None:
        return None
    return type(instance)._default_manager.filter(pk=instance.pk).values().first()
