#!/usr/bin/env python
"""Django 命令行入口。

用法（项目根目录）：
    .venv\\Scripts\\python.exe manage.py check
    .venv\\Scripts\\python.exe manage.py migrate
    .venv\\Scripts\\python.exe manage.py runserver 127.0.0.1:8000
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:  # pragma: no cover - 环境缺失时的明确提示
        raise ImportError(
            "无法导入 Django，请确认已激活项目内隔离环境 .venv 并使用其中的 Python。"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
