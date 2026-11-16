"""T0 环境自检脚本（只读环境事实 + 临时内存库探测）。

用途：证明本机隔离环境可以导入 Django 与 SQLite，并且 Django 的 SQLite 后端
确实不具备 SELECT FOR UPDATE（这是设计文档中并发写入结论的官方依据对应事实）。

本脚本**不创建任何业务模型、迁移或项目文件**；探测用数据库使用 `:memory:`，
进程退出即消失。输出为 JSON，便于写入 docs/实施/证据/ 留痕。

用法（在项目根目录）：
    .venv\\Scripts\\python.exe tools\\check_env.py
"""

from __future__ import annotations

import json
import platform
import sqlite3
import sys


def collect_python_facts() -> dict:
    return {
        "python_version": sys.version.split()[0],
        "python_full_version": sys.version,
        "python_implementation": platform.python_implementation(),
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "sqlite_library_version": sqlite3.sqlite_version,
    }


def collect_sqlite_stdlib_probe() -> dict:
    """直接用标准库 sqlite3 做一次建表/写入/读取往返。"""
    conn = sqlite3.connect(":memory:")
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, amount_cents INTEGER NOT NULL)")
        cur.execute("INSERT INTO probe (amount_cents) VALUES (?)", (0,))
        cur.execute("INSERT INTO probe (amount_cents) VALUES (?)", (3000,))
        cur.execute("SELECT id, amount_cents FROM probe ORDER BY id")
        rows = cur.fetchall()
        cur.execute("PRAGMA foreign_keys")
        fk_default = cur.fetchone()[0]
        cur.execute("SELECT sqlite_version()")
        engine_version = cur.fetchone()[0]
        return {
            "roundtrip_rows": rows,
            "zero_is_distinct_from_missing": rows[0][1] == 0 and rows[1][1] == 3000,
            "pragma_foreign_keys_default": fk_default,
            "engine_version": engine_version,
        }
    finally:
        conn.close()


def collect_django_probe() -> dict:
    """用 Django 配置一个内存 SQLite 库，验证后端可连接并完成读写与事务回滚。"""
    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEBUG=False,
            SECRET_KEY="t0-environment-probe-not-a-secret",
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
            INSTALLED_APPS=[],
            USE_TZ=True,
            TIME_ZONE="Asia/Shanghai",
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        )
    django.setup()

    from django.db import connection, transaction

    facts: dict = {"django_version": django.get_version()}
    facts["backend_engine"] = connection.settings_dict["ENGINE"]
    facts["backend_vendor"] = connection.vendor
    features = connection.features
    facts["has_select_for_update"] = features.has_select_for_update
    facts["supports_transactions"] = features.supports_transactions
    facts["can_release_savepoints"] = features.can_release_savepoints
    facts["supports_foreign_keys"] = features.supports_foreign_keys
    facts["supports_deferrable_unique_constraints"] = getattr(
        features, "supports_deferrable_unique_constraints", None
    )

    with connection.cursor() as cur:
        cur.execute("SELECT sqlite_version()")
        facts["server_version"] = cur.fetchone()[0]
        cur.execute("CREATE TABLE t0_probe (id INTEGER PRIMARY KEY, amount_cents INTEGER NOT NULL)")
        cur.execute("INSERT INTO t0_probe (amount_cents) VALUES (%s)", [0])
        cur.execute("INSERT INTO t0_probe (amount_cents) VALUES (%s)", [3000])
        cur.execute("SELECT COUNT(*) FROM t0_probe")
        facts["inserted_rows"] = cur.fetchone()[0]
        cur.execute("PRAGMA journal_mode")
        facts["journal_mode"] = cur.fetchone()[0]
        cur.execute("PRAGMA foreign_keys")
        facts["pragma_foreign_keys"] = cur.fetchone()[0]

    # 事务回滚探测：故意在事务内写入后抛错，行数不应增加。
    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("INSERT INTO t0_probe (amount_cents) VALUES (%s)", [4500])
            raise RuntimeError("probe rollback")
    except RuntimeError:
        pass
    with connection.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM t0_probe")
        facts["rows_after_rollback"] = cur.fetchone()[0]
    facts["rollback_works"] = facts["rows_after_rollback"] == facts["inserted_rows"]

    connection.close()
    return facts


def main() -> int:
    report = {
        "check": "T0 environment probe",
        "python": collect_python_facts(),
        "stdlib_sqlite3": collect_sqlite_stdlib_probe(),
        "django": collect_django_probe(),
    }
    report["verdict"] = {
        "django_importable": bool(report["django"]["django_version"]),
        "sqlite_usable": report["stdlib_sqlite3"]["zero_is_distinct_from_missing"]
        and report["django"]["rollback_works"],
        "sqlite_lacks_select_for_update": report["django"]["has_select_for_update"] is False,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = all(report["verdict"].values())
    print("\nVERDICT: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
