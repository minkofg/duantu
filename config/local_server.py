"""One serving process per project/port, including PyCharm and CLI entry points."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
from django.core.management import CommandError


@contextmanager
def server_lease(root, port):
    directory = Path(root) / ".local-run" / "server-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{int(port)}.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise CommandError(f"本项目端口 {port} 已有服务。请使用现有网页，更新代码后从启动入口重启服务。") from error
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def port_is_serving(address, port):
    host = address if address not in ("0.0.0.0", "::", "") else "127.0.0.1"
    try:
        with socket.create_connection((host, int(port)), timeout=.3):
            return True
    except OSError:
        return False
