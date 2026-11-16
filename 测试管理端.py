r"""管理端36项专项回归：项目内临时目录，保留日志与真实退出码。

在项目目录运行：.venv\Scripts\python.exe 测试管理端.py
需要本机现有的Python/Edge执行权限，不修改业务配置或宿主守卫。
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import subprocess
import tempfile


MODULES = (
    "planning.test_management_metrics", "planning.test_management_completion",
    "planning.test_management_browser", "catalog.test_admin_reference",
    "sharing.test_admin_reasons", "planning.test_review_fixes.AdminMaintenanceTests",
    "planning.tests.CatalogAdminScopeTests",
)


def main():
    root = Path(__file__).resolve().parent
    python = root / ".venv/Scripts/python.exe"
    if not python.is_file():
        raise SystemExit("找不到本项目既有.venv，请使用实际项目目录运行此入口。")
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    output = root / ".local-run" / f"admin-tests-{stamp}-{os.getpid()}"
    temporary = output / "tmp"
    temporary.mkdir(parents=True)
    # Exercise creation and cleanup before starting the full suite.
    with tempfile.TemporaryDirectory(dir=temporary, prefix="permission-check-") as probe:
        sample = Path(probe) / "writable.txt"
        sample.write_text("temporary directory check", encoding="utf-8")
        sample.unlink()
    env = dict(os.environ)
    env.update(TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary),
               TRAVEL_TEST_ARTIFACTS=str(output / "artifacts"), PYTHONIOENCODING="utf-8")
    command = [str(python), str(root / "manage.py"), "test", *MODULES, "--noinput", "--verbosity=1"]
    print(f"测试日志与截图：{output}", flush=True)
    with (output / "tests.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        for line in process.stdout:
            log.write(line)
            log.flush()
            print(line, end="", flush=True)
        exit_code = process.wait()
    result = {
        "modules": list(MODULES), "project": str(root), "test_exit_code": exit_code,
        "temporary_directory": str(temporary), "artifacts": str(output / "artifacts"),
        "test_database_removed": not (root / "test_db.sqlite3").exists(),
        "temporary_entries_after": sorted(path.name for path in temporary.iterdir()),
        "completed_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
    }
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "exitcode.txt").write_text(str(exit_code) + "\n", encoding="ascii")
    print(f"测试进程退出码：{exit_code}；结果：{output / 'result.json'}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
