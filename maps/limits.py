"""每日调用次数闸门（进程内）。

限制说明（不夸大）：
- 这是**本进程**的护栏，防止页面或脚本把额度打满；进程重启后计数归零；
- 权威配额始终在供应商控制台，本模块不声称等同于计费口径；
- 不写数据库、不写文件、不写会话：它只是一次在线显示的调用护栏。
"""

from __future__ import annotations

import threading

from django.utils import timezone


class DailyCounter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day = ""
        self._used = 0

    def _today(self) -> str:
        return timezone.localdate().isoformat()

    def used(self) -> int:
        with self._lock:
            return self._used if self._day == self._today() else 0

    def take(self, limit: int) -> bool:
        """尝试占用一次调用；`limit <= 0` 一律拒绝（未开启额度就不发请求）。"""

        if int(limit) <= 0:
            return False
        with self._lock:
            today = self._today()
            if self._day != today:
                self._day = today
                self._used = 0
            if self._used >= int(limit):
                return False
            self._used += 1
            return True

    def reset(self) -> None:
        with self._lock:
            self._day = ""
            self._used = 0


#: 同源服务代理与后台 Web Service 客户端共用一个额度护栏
provider_calls = DailyCounter()
