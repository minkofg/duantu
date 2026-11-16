"""冻结清单：算法/核算源码 SHA256、环境、任务与夹具定义、内容摘要。

规则（与任务文件一致）：

- 冻结内容**改变时拒绝同批续跑**（`verify_manifest` 抛错），不覆盖旧证据；
- 清单**自身**也要先自校验：字段被改而摘要未改时，重算内容摘要后拒绝；
- 内容摘要 `content_digest` 覆盖：schema、数据集哈希、算法与核算源码哈希、算法版本、
  参数、10 个种子、**实验组定义**、任务定义、夹具定义、每任务基础输入快照；
- 环境信息（Python/平台/依赖版本）**单独记录**，不纳入内容摘要；
- 清单写入使用**同目录临时文件 + 原子替换**，避免半写文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from . import RehearsalBoundaryError  # noqa: E402
from . import fixtures as fixture_defs  # noqa: E402
from . import tasks as task_defs  # noqa: E402

#: 参与哈希的源码（算法与核算：只读、不改）
SOURCE_GLOBS: tuple[str, ...] = (
    "routesearch/*.py",
    "tripcalc/*.py",
)

#: 冻结清单自身的 schema；改变它就意味着新批次（摘要会随之变化）
MANIFEST_SCHEMA = 2

#: 纳入内容摘要的字段（环境与摘要自身不在其中）
FROZEN_FIELDS: tuple[str, ...] = (
    "schema",
    "algorithm_version",
    "dataset",
    "source_sha256",
    "source_digest",
    "params",
    "seeds",
    "groups",
    "tasks",
    "fixtures",
    "task_inputs",
)


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """同目录临时文件 + 原子替换（字节版）；失败时不破坏原文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        with temp.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + 原子替换；失败时不破坏原文件。"""

    atomic_write_bytes(path, text.encode("utf8"))


def source_hashes() -> dict[str, str]:
    """算法与核算源码的逐文件 SHA256（相对项目根路径）。"""

    hashes: dict[str, str] = {}
    for pattern in SOURCE_GLOBS:
        for path in sorted(ROOT.glob(pattern)):
            hashes[str(path.relative_to(ROOT)).replace("\\", "/")] = sha256_file(path)
    if not hashes:
        raise RehearsalBoundaryError("没有找到任何算法/核算源码，冻结清单不成立。")
    return hashes


def combined_source_digest(hashes: dict[str, str]) -> str:
    payload = "\n".join(f"{name}:{digest}" for name, digest in sorted(hashes.items()))
    return sha256_bytes(payload.encode("utf8"))


def environment() -> dict:
    """实际环境（**单独记录**，不参与内容摘要，避免换机器导致续跑被误拒）。"""

    info = {
        "python_version": sys.version.split()[0],
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
    }
    try:
        import django

        info["django_version"] = django.get_version()
    except Exception:  # noqa: BLE001 - 环境记录失败不影响演练
        info["django_version"] = "unknown"
    return info


def dataset_hashes() -> dict[str, str]:
    path = ROOT / task_defs.DATASET_PATH
    if not path.exists():
        raise RehearsalBoundaryError(f"合成数据集不存在：{task_defs.DATASET_PATH}")
    return {task_defs.DATASET_PATH: sha256_file(path)}


def build_manifest() -> dict:
    """构建完整冻结清单（不写盘）。"""

    from routesearch import ALGORITHM_VERSION

    hashes = source_hashes()
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "label": "T6 准备阶段合成演练冻结清单",
        "notice": "合成演练，非正式论文实证",
        "algorithm_version": ALGORITHM_VERSION,
        "dataset": {
            "path": task_defs.DATASET_PATH,
            "dataset_id": task_defs.DATASET_ID,
            "sha256": dataset_hashes(),
        },
        "source_sha256": hashes,
        "source_digest": combined_source_digest(hashes),
        "params": task_defs.PARAMS.as_dict(),
        "seeds": list(task_defs.SEEDS),
        "groups": {
            task_defs.GROUP_RANDOM: task_defs.GROUP_LABELS[task_defs.GROUP_RANDOM],
            task_defs.GROUP_FIXTURE: task_defs.GROUP_LABELS[task_defs.GROUP_FIXTURE],
        },
        "tasks": [spec.spec_payload() for spec in task_defs.TASKS],
        "fixtures": fixture_defs.fixture_payload(),
        "task_inputs": task_defs.frozen_inputs(),
        "environment": environment(),
    }
    manifest["content_digest"] = content_digest(manifest)
    return manifest


def content_digest(manifest: dict) -> str:
    """内容摘要：覆盖会影响演练结果的全部冻结内容（不含环境与摘要自身）。"""

    payload = {key: manifest.get(key) for key in FROZEN_FIELDS}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(text.encode("utf8"))


def manifest_integrity_problems(stored: dict) -> list[str]:
    """清单**自身**的问题：字段被改而摘要未改（或摘要被改而内容未变）。"""

    problems: list[str] = []
    if not isinstance(stored, dict):
        return ["清单不是 JSON 对象"]
    for key in FROZEN_FIELDS:
        if key not in stored:
            problems.append(f"缺少冻结字段：{key}")
    recorded = stored.get("content_digest")
    if not recorded:
        problems.append("缺少 content_digest")
        return problems
    recomputed = content_digest(stored)
    if recomputed != recorded:
        problems.append(
            f"清单内容与记录摘要不一致（字段被改而摘要未改）：记录 {recorded}，重算 {recomputed}"
        )
    return problems


def write_manifest(path: Path, manifest: dict) -> None:
    atomic_write_text(path, json.dumps(manifest, ensure_ascii=False, indent=2))


def load_manifest(path: Path) -> dict:
    if not path.exists():
        raise RehearsalBoundaryError(f"冻结清单不存在：{path}；先运行 freeze。")
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except json.JSONDecodeError as exc:
        raise RehearsalBoundaryError(f"冻结清单不是合法 JSON（{path}）：{exc}") from None


def verify_manifest(stored: dict, *, current: dict | None = None) -> dict:
    """校验清单自身完整性 + 冻结内容未漂移；任一不满足都**拒绝**且不写任何文件。"""

    problems = manifest_integrity_problems(stored)
    if problems:
        raise RehearsalBoundaryError("冻结清单自身校验失败，拒绝继续（不覆盖旧证据）：" + "；".join(problems))

    current = current or build_manifest()
    if stored.get("content_digest") != current["content_digest"]:
        drifted = sorted(
            key for key in FROZEN_FIELDS if stored.get(key) != current.get(key)
        )
        raise RehearsalBoundaryError(
            "冻结内容已改变，拒绝同批续跑（不覆盖旧证据）。变化字段："
            + ("、".join(drifted) if drifted else "仅摘要不一致")
            + f"；原摘要 {stored.get('content_digest')}，当前 {current['content_digest']}。"
            "请把旧证据归档到历史目录后重新 freeze，或用同一冻结摘要重跑。"
        )
    return current


def batch_id(manifest: dict) -> str:
    return str(manifest["content_digest"])[:16]


__all__ = [
    "FROZEN_FIELDS",
    "MANIFEST_SCHEMA",
    "ROOT",
    "SOURCE_GLOBS",
    "atomic_write_bytes",
    "atomic_write_text",
    "batch_id",
    "build_manifest",
    "combined_source_digest",
    "content_digest",
    "dataset_hashes",
    "environment",
    "load_manifest",
    "manifest_integrity_problems",
    "sha256_bytes",
    "sha256_file",
    "source_hashes",
    "verify_manifest",
    "write_manifest",
]
