"""项目级 AppConfig：为 SQLite 连接设置临时存储与等待时间。

两条实测结论（证据见 docs/实施/证据/T2 系列）：

1. 这里**不**在 `connection_created` 里强制 `PRAGMA journal_mode=WAL`。
   Django 的 `TestCase.setUpTestData` 在事务内建连，此时切换日志模式会直接失败
   （实测报 `unable to open database file`），属于连接期副作用过强。
2. 本机 `%TEMP%` 目录不可写，SQLite 需要临时文件时返回 `SQLITE_CANTOPEN`
   （同一测试类内第二个用例插入带延迟外键的表时复现）。因此强制
   `PRAGMA temp_store=MEMORY`，让 SQLite 的临时存储只留在内存里。

SQLite 没有行锁，并发写保护靠带预期 revision 的条件更新、唯一约束与短事务；
`busy_timeout` 只决定等待多久后返回结构化忙碌。
"""

from __future__ import annotations

from django.apps import AppConfig
from django.db.backends.signals import connection_created

BUSY_TIMEOUT_MS = 20000


def _apply_sqlite_pragmas(sender, connection, **kwargs) -> None:  # noqa: ANN001
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA temp_store=MEMORY;")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")


class ConfigAppConfig(AppConfig):
    name = "config"
    label = "config"
    verbose_name = "项目配置"

    def ready(self) -> None:
        connection_created.connect(_apply_sqlite_pragmas, dispatch_uid="config.sqlite_pragmas")
